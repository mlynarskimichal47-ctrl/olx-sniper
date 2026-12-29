import os
import re
import json
import time
from datetime import datetime, timezone, timedelta
from curl_cffi import requests as cf_requests
from google import genai
from google.genai import types

# ==================== KONFIGURACJA ====================

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

# Dopasuj nazwę pliku do tej, którą commitujesz w swoim pliku .github/workflows/*.yml
HISTORY_FILE = "seen_offers.json"
MAX_HISTORY_SIZE = 5000

MODEL_SITO = "gemini-3.5-flash-lite"
# Mocniejszy model z wyszukiwaniem Google. Jeśli w AI Studio ma inne ID (np. gemini-2.5-flash), zmień tu:
MODEL_AUDYTOR = "gemini-3.5-flash"

BATCH_SIZE = 15
MAX_OFFER_AGE_HOURS = 24
MIN_PRICE = 300
MAX_PRICE = 5000

TODAY_STR = datetime.now().strftime("%Y-%m-%d")

# Źródła skanowania: wąskie, płynne kategorie w Polsce + szerszy skan lokalny
SOURCES = [
    {
        "name": "📍 LOKALNIE (Lublin +30km)",
        "is_local": True,
        # <<< WPISZ tu dokładny city_id Lublina ze swojego poprzedniego olx_sniper.py
        "url": (
            f"https://www.olx.pl/api/v1/offers/?offset=0&limit=40"
            f"&city_id=WPISZ_CITY_ID_LUBLINA&distance=30"
            f"&owner_type=private&sort_by=created_at:desc"
            f"&filter_float_price:from={MIN_PRICE}&filter_float_price:to={MAX_PRICE}"
        ),
    },
    {
        "name": "📦 POLSKA — Elektronika",
        "is_local": False,
        "url": (
            f"https://www.olx.pl/api/v1/offers/?offset=0&limit=40"
            f"&category_id=99&courier=1&owner_type=private&sort_by=created_at:desc"
            f"&filter_float_price:from={MIN_PRICE}&filter_float_price:to={MAX_PRICE}"
        ),
    },
    {
        "name": "📦 POLSKA — Konsole (Xbox/PS5/Switch)",
        "is_local": False,
        "url": (
            f"https://www.olx.pl/api/v1/offers/?offset=0&limit=30"
            f"&category_id=99&query=konsola&courier=1&owner_type=private&sort_by=created_at:desc"
            f"&filter_float_price:from={MIN_PRICE}&filter_float_price:to={MAX_PRICE}"
        ),
    },
    {
        "name": "📦 POLSKA — Karty graficzne (RTX)",
        "is_local": False,
        "url": (
            f"https://www.olx.pl/api/v1/offers/?offset=0&limit=30"
            f"&category_id=99&query=rtx&courier=1&owner_type=private&sort_by=created_at:desc"
            f"&filter_float_price:from=500&filter_float_price:to={MAX_PRICE}"
        ),
    },
    {
        "name": "📦 POLSKA — LEGO",
        "is_local": False,
        "url": (
            f"https://www.olx.pl/api/v1/offers/?offset=0&limit=30"
            f"&category_id=88&query=lego&courier=1&owner_type=private&sort_by=created_at:desc"
            f"&filter_float_price:from={MIN_PRICE}&filter_float_price:to={MAX_PRICE}"
        ),
    },
]

# ==================== TWARDE FILTRY PYTHON ====================

# Zbanowane kategorie po CID w adresie URL:
# CID5=Motoryzacja, CID87=Moda/Zegarki, CID751=Muzyka/Instrumenty, CID628=Dom i Ogród
BANNED_URL_CIDS = ("-CID5-", "-CID87-", "-CID751-", "-CID628-")

BLACKLIST_KEYWORDS = (
    "puste pudełko", "puste pudelko", "sam karton", "samo pudełko", "samo pudelko",
    "sama instrukcja", "bez klocków", "bez klockow", "ostateczna cena",
    "uszkodzon", "na części", "na czesci", "nie działa", "nie dziala",
    "niesprawn", "do naprawy", "zablokowan", "blokada icloud", "raty operator",
    "narty", "biegówki", "biegowki", "ochraniacz", "felgi", "opony",
    "tłumik", "wtryskiwacz", "vintage", "spalinow", "depilator",
    "kołyska", "łóżeczko", "wózek", "fotelik", "autoryzowany dealer",
    "wystawiamy fv", "wystawiam fv", "faktura vat 23", "lombard", "komis",
)

# Kody magazynowe handlarzy w stylu KM_R3-29_A0918 / HAM_R87-2_B0304
DEALER_SKU_REGEX = re.compile(r"\b[A-Z]{2,5}_[A-Z0-9]+-[A-Z0-9]+_[A-Z0-9]+\b")


class QuotaExceededError(Exception):
    pass


# ==================== NARZĘDZIA POMOCNICZE ====================

def load_history() -> list[str]:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return [str(x) for x in data] if isinstance(data, list) else []
    except Exception:
        return []


def save_history(history: list[str]) -> None:
    trimmed = history[-MAX_HISTORY_SIZE:]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f)


def clean_html(text: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", no_tags).strip()


def extract_json(text: str):
    cleaned = re.sub(r"```(?:json)?", "", text or "").strip().strip("`")
    match = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
    if not match:
        raise ValueError(f"Brak JSON w odpowiedzi: {cleaned[:200]}")
    return json.loads(match.group(1))


def is_quota_error(err: Exception) -> bool:
    msg = str(err).upper()
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg


def extract_price(offer: dict) -> float | None:
    for param in offer.get("params", []):
        if param.get("key") == "price":
            val = param.get("value", {}).get("value")
            if isinstance(val, (int, float)):
                return float(val)
    return None


def is_offer_fresh(created_time_str: str) -> bool:
    if not created_time_str:
        return False
    try:
        created_dt = datetime.fromisoformat(created_time_str)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - created_dt.astimezone(timezone.utc)
        return age <= timedelta(hours=MAX_OFFER_AGE_HOURS)
    except Exception:
        return False


def fetch_offers(url: str) -> list[dict]:
    if "WPISZ_CITY_ID" in url:
        print("⚠️ Pominięto lokalne źródło — wpisz city_id Lublina w SOURCES.")
        return []
    try:
        resp = cf_requests.get(url, impersonate="chrome", timeout=20)
        if resp.status_code != 200:
            print(f"⚠️ Błąd OLX HTTP {resp.status_code} dla {url[:70]}...")
            return []
        return resp.json().get("data", [])
    except Exception as e:
        print(f"⚠️ Wyjątek przy pobieraniu OLX: {e}")
        return []


def prefilter_offer(raw: dict, source: dict) -> dict | None:
    # 1. Wyłącznie osoby prywatne
    if raw.get("business") is True:
        return None

    # 2. Tylko świeże ogłoszenia (bez odświeżanych leżaków)
    if not is_offer_fresh(raw.get("created_time", "")):
        return None

    url = raw.get("url", "")
    title = (raw.get("title") or "").strip()
    desc = clean_html(raw.get("description", ""))

    # 3. Ban kategorii po CID w linku
    if any(cid in url for cid in BANNED_URL_CIDS):
        return None

    # 4. Z kategorii Dla dzieci (CID88) przepuszczamy wyłącznie LEGO
    if "-CID88-" in url and "lego" not in title.lower():
        return None

    # 5. Widełki cenowe
    price = extract_price(raw)
    if price is None or price < MIN_PRICE or price > MAX_PRICE:
        return None

    # 6. Czarna lista słów i kody magazynowe handlarzy
    full_text_lower = f"{title} {desc}".lower()
    if any(word in full_text_lower for word in BLACKLIST_KEYWORDS):
        return None
    if DEALER_SKU_REGEX.search(f"{title} {desc}"):
        return None

    city = raw.get("location", {}).get("city", {}).get("name", "Polska")

    return {
        "id": str(raw["id"]),
        "title": title,
        "price": int(price),
        "url": url,
        "city": city,
        "desc": desc[:700],
        "source_name": source["name"],
        "is_local": source["is_local"],
    }


# ==================== ETAP 1: SITO (PACZKI PO 15) ====================

def run_sito(client: genai.Client, batch: list[dict]) -> list[str]:
    items_block = []
    for o in batch:
        items_block.append(
            f"ID: {o['id']} | Cena: {o['price']} zł | Miasto: {o['city']} | "
            f"Tytuł: {o['title']} | Opis: {o['desc'][:300]}"
        )

    prompt = f"""Dzisiaj jest {TODAY_STR}. Jesteś pierwszym sitem dla flippera elektroniki, konsol, kart graficznych, markowego audio/AGD i drogich zestawów LEGO w Polsce.
Przejrzyj listę ofert z OLX i wybierz WYŁĄCZNIE te ID, które wyglądają na realną okazję cenową (min. 25-30% poniżej realnej ceny rynkowej używek i min. 200 zł zysku).

ODRZUCAAJ BEZWZGLĘDNIE:
- stare laptopy biznesowe/poleasingowe (poniżej 10. generacji Intela, bez mocnego GPU),
- sprzęt estradowy, budowlany B2B (np. niwelatory Hilti), elektronarzędzia sieciowe,
- niszowe akcesoria, części, stare gry z rysami, stare podstawowe ekspresy,
- oferty w zwykłych cenach rynkowych.

Zwróć wyłącznie JSON w formacie: {{"candidates": ["ID1", "ID2"]}}. Jeśli nic nie jest okazją, zwróć {{"candidates": []}}.

OFERTY:
""" + "\n".join(items_block)

    try:
        resp = client.models.generate_content(
            model=MODEL_SITO,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        data = extract_json(resp.text)
        return [str(x) for x in data.get("candidates", [])]
    except Exception as e:
        if is_quota_error(e):
            raise QuotaExceededError(str(e))
        print(f"⚠️ Błąd Sita: {e}")
        return []


# ==================== ETAP 2: AUDYTOR (GOOGLE SEARCH) ====================

def run_audytor(client: genai.Client, offer: dict) -> dict | None:
    prompt = f"""Dzisiaj jest {TODAY_STR}. Jesteś surowym Audytorem (adwokatem diabła) dla flippera na OLX.
Twoim zadaniem jest ZNALEŹĆ POWÓD, ŻEBY ODRZUCIĆ ofertę, a przepuścić tylko prawdziwe, płynne okazje.

OBOWIĄZKOWO UŻYJ WYSZUKIWARKI GOOGLE, aby sprawdzić:
1. Dokładną generację i model produktu (nie myl wersji np. Halo vs Halo+, starych DeLonghi Magnifica z nowymi, starych laptopów z nowymi).
2. Realne ceny sprzedaży używanych sztuk w Polsce (OLX / Allegro Lokalnie) oraz nowych na promocjach.
3. Ważność gwarancji względem dzisiejszej daty ({TODAY_STR}) — jeśli data zakupu + 2 lata minęła, gwarancji NIE MA.

KRYTERIA ODRZUCENIA (ustaw approved=false):
- Zysk NETTO po doliczeniu 5% Pakietu Ochronnego i 25 zł wysyłki jest mniejszy niż 200 zł LUB marża netto jest mniejsza niż 25%.
- Niska płynność / wąska nisza / sprzęt B2B bez faktury (np. Hilti Nuron, sprzęt estradowy) / ryzyko kradzieży lub leasingu.
- Sprzęt z wadami wizualnymi/technicznymi przy gabarycie, zużyte filtry/baterie, stare poleasingowe laptopy.
- Oszustwo (SCAM): opis brzmi jak tłumaczenie z niemieckiego Kleinanzeigen, sprzeczności (stan "Nowe" przy złożonym LEGO, "wysyłka na mój koszt" przy absurdanie niskiej cenie wycofanego LEGO).
  * WYJĄTEK DLA SCAMU: jeśli oferta jest LOKALNA ({offer['is_local']}), a cena jest wybitna mimo podejrzenia scamu, możesz ją przepuścić z flagą "scam_warning": true (do weryfikacji wyłącznie przy odbiorze osobistym za gotówkę). Jeśli oferta NIE jest lokalna i pachnie scamem -> ZAWSZE approved=false.

OFERTA DO AUDYTU:
- Źródło: {offer['source_name']} (Lokalna: {offer['is_local']})
- Tytuł: {offer['title']}
- Cena: {offer['price']} zł
- Miasto: {offer['city']}
- Opis: {offer['desc']}

Zwróć WYŁĄCZNIE poprawny obiekt JSON bez dodatkowego tekstu:
{{
  "approved": true/false,
  "market_value": "np. 1200 - 1400 zł",
  "net_profit": "np. 350 - 500 zł",
  "scam_warning": true/false,
  "reason": "1-2 konkretne zdania: realna płynność i główne ryzyko do sprawdzenia."
}}"""

    try:
        resp = client.models.generate_content(
            model=MODEL_AUDYTOR,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1,
            ),
        )
        result = extract_json(resp.text)
        # Twarda blokada ogólnopolskich scamów
        if result.get("scam_warning") and not offer["is_local"]:
            result["approved"] = False
        return result
    except Exception as e:
        if is_quota_error(e):
            raise QuotaExceededError(str(e))
        print(f"⚠️ Błąd Audytora dla ID {offer['id']}: {e}")
        return None


# ==================== TELEGRAM ====================

def send_telegram(offer: dict, audit: dict) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Brak konfiguracji TELEGRAM_TOKEN / TELEGRAM_CHAT_ID.")
        return

    scam_banner = ""
    if audit.get("scam_warning"):
        scam_banner = "⚠️ <b>PODEJRZENIE SCAMU — TYLKO ODBIÓR OSOBISTY ZA GOTÓWKĘ!</b>\n\n"

    text = (
        f"{scam_banner}"
        f"{offer['source_name']}\n"
        f"🔥 <b>OKAZJA:</b> {offer['title']}\n"
        f"💰 <b>Cena:</b> {offer['price']} zł ({offer['city']})\n"
        f"📈 <b>Rynek (zweryfikowane):</b> {audit.get('market_value', 'b/d')}\n"
        f"💵 <b>Zysk netto:</b> {audit.get('net_profit', 'b/d')}\n"
        f"🕵️ <b>Audytor:</b> {audit.get('reason', '')}\n"
        f"🔗 {offer['url']}"
    )

    try:
        cf_requests.post(
            f"[https://api.telegram.org/bot](https://api.telegram.org/bot){TELEGRAM_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=15,
        )
    except Exception as e:
        print(f"⚠️ Błąd wysyłki na Telegram: {e}")


# ==================== GŁÓWNA PĘTLA ====================

def main():
    client = genai.Client(api_key=GEMINI_API_KEY)
    history_list = load_history()
    seen_ids = set(history_list)

    to_analyze: list[dict] = []
    run_seen: set[str] = set()

    print(f"🚀 Start skanu ({TODAY_STR}). Zapisanych ID w historii: {len(seen_ids)}")

    for source in SOURCES:
        raw_offers = fetch_offers(source["url"])
        print(f"   {source['name']}: pobrano {len(raw_offers)} ofert")

        for raw in raw_offers:
            oid = str(raw.get("id", ""))
            if not oid or oid in seen_ids or oid in run_seen:
                continue
            run_seen.add(oid)

            cleaned = prefilter_offer(raw, source)
            if cleaned is None:
                # Odrzucone przez twarde filtry Pythona — zapisujemy, żeby nie mielić ponownie
                seen_ids.add(oid)
                history_list.append(oid)
            else:
                to_analyze.append(cleaned)

        time.sleep(1)

    print(f"🔍 Po pre-filtrach Pythona zostało {len(to_analyze)} świeżych ofert do Sita.")

    try:
        for i in range(0, len(to_analyze), BATCH_SIZE):
            batch = to_analyze[i : i + BATCH_SIZE]
            print(f"📦 Sito: analizuję paczkę {i // BATCH_SIZE + 1} ({len(batch)} ofert)...")

            shortlisted_ids = set(run_sito(client, batch))
            print(f"   → Sito przepuściło do Audytora: {len(shortlisted_ids)} szt.")

            for offer in batch:
                if offer["id"] in shortlisted_ids:
                    print(f"🕵️ Audytor sprawdza: {offer['title']} ({offer['price']} zł)...")
                    audit = run_audytor(client, offer)
                    if audit and audit.get("approved"):
                        print(f"   ✅ ZATWIERDZONE: {offer['title']}")
                        send_telegram(offer, audit)
                    else:
                        reason = audit.get("reason", "odrzucone") if audit else "błąd"
                        print(f"   ❌ Odrzucone przez Audytora: {reason}")
                    time.sleep(2)

            # Zapisujemy ID dopiero PO udanej analizie paczki (brak utraty ofert przy błędzie 429)
            for offer in batch:
                if offer["id"] not in seen_ids:
                    seen_ids.add(offer["id"])
                    history_list.append(offer["id"])

            time.sleep(2)

    except QuotaExceededError:
        print("🛑 Przekroczono limit Gemini API (429). Natychmiastowe przerwanie — nieprzeskanowane oferty czekają na kolejny cykl.")
    finally:
        save_history(history_list)
        print(f"💾 Zapisano historię ({len(history_list)} ID). Koniec.")


if __name__ == "__main__":
    main()
