import json
import os
import re
import time
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

GOV_PAGE_URL = "https://www.gov.cy/moh-phs/documents/diimereyonta-farmakeia/"
GEOCACHE_PATH = "data/geocache.json"
OVERRIDES_PATH = "data/coords_overrides.json"
OUTPUT_PATH = "data/pharmacies.json"
CYPRUS_TZ = ZoneInfo("Asia/Nicosia")

NOMINATIM_HEADERS = {
    "User-Agent": "OnCallPharmCY/1.0 (https://github.com/AlexOpus6/oncallpharm-cy)"
}

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "el-GR,el;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.gov.cy/",
    "Upgrade-Insecure-Requests": "1",
}

IMPERSONATE_PROFILES = ["chrome124", "chrome", "safari17_0", "edge101"]

PHONE_PREFIX_TO_DISTRICT = {
    "22": "Λευκωσία",
    "23": "Αμμόχωστος",
    "24": "Λάρνακα",
    "25": "Λεμεσός",
    "26": "Πάφος",
}

DISTRICT_KEYWORDS = {
    "λευκωσ": "Λευκωσία",
    "nicosia": "Λευκωσία",
    "λεμεσ": "Λεμεσός",
    "limassol": "Λεμεσός",
    "λαρνακ": "Λάρνακα",
    "λάρνακ": "Λάρνακα",
    "larnaca": "Λάρνακα",
    "παφ": "Πάφος",
    "πάφ": "Πάφος",
    "paphos": "Πάφος",
    "αμμοχ": "Αμμόχωστος",
    "αμμόχ": "Αμμόχωστος",
    "famagusta": "Αμμόχωστος",
}


def load_json_file(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_geocache(cache):
    os.makedirs(os.path.dirname(GEOCACHE_PATH), exist_ok=True)
    with open(GEOCACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def load_previous_sources():
    if os.path.exists(OUTPUT_PATH):
        try:
            with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                return [("", u) for u in data.get("sources", [])]
        except Exception:
            pass
    return []


def fetch_with_retry(url, timeout=25):
    last_err = None
    for profile in IMPERSONATE_PROFILES:
        try:
            session = cffi_requests.Session(impersonate=profile)
            resp = session.get(url, headers=BROWSER_HEADERS, timeout=timeout)
            if resp.status_code == 200:
                return resp, session
            last_err = f"HTTP {resp.status_code} ({profile})"
        except Exception as e:
            last_err = str(e)
        time.sleep(2)
    raise RuntimeError(f"Αποτυχία λήψης {url}: {last_err}")


def geocode_address(cache_key, full_name, address, municipality, district, cache, overrides):
    # 0. Χειροκίνητες διορθώσεις (πάντα προτεραιότητα)
    if cache_key in overrides:
        return overrides[cache_key]

    if cache_key in cache:
        return cache[cache_key]

    # 1. Αναζήτηση του ίδιου του φαρμακείου (POI) στο OpenStreetMap
    if full_name and (municipality or district):
        try:
            poi_query = f"{full_name}, {municipality or district}, Cyprus"
            resp = requests.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": poi_query, "format": "json", "limit": 3, "countrycodes": "cy"},
                headers=NOMINATIM_HEADERS,
                timeout=15,
            )
            time.sleep(1.1)
            for r in resp.json():
                if r.get("type") == "pharmacy":
                    coords = {"lat": float(r["lat"]), "lng": float(r["lon"])}
                    cache[cache_key] = coords
                    return coords
        except Exception as e:
            print(f"Nominatim POI error for '{full_name}': {e}")

    # 2. Structured αναζήτηση στο ArcGIS (ξεχωριστά οδός και δήμος)
    try:
        resp = requests.get(
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates",
            params={
                "address": address,
                "city": municipality or district,
                "region": district,
                "sourceCountry": "CYP",
                "f": "json",
                "maxLocations": 1,
            },
            headers=NOMINATIM_HEADERS,
            timeout=15,
        )
        data = resp.json()
        candidates = data.get("candidates", [])
        if candidates and candidates[0].get("score", 0) >= 80:
            loc = candidates[0]["location"]
            coords = {"lat": float(loc["y"]), "lng": float(loc["x"])}
            cache[cache_key] = coords
            return coords
    except Exception as e:
        print(f"ArcGIS structured error for '{address}, {municipality}': {e}")

    # 3. Fallback: ArcGIS SingleLine (χωρίς να μπλέκει district αν υπάρχει municipality)
    parts = [p for p in [address, municipality or district, "Cyprus"] if p]
    query = ", ".join(parts)
    try:
        resp = requests.get(
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates",
            params={"SingleLine": query, "sourceCountry": "CYP", "f": "json", "maxLocations": 1},
            headers=NOMINATIM_HEADERS,
            timeout=15,
        )
        data = resp.json()
        candidates = data.get("candidates", [])
        if candidates and candidates[0].get("score", 0) >= 75:
            loc = candidates[0]["location"]
            coords = {"lat": float(loc["y"]), "lng": float(loc["x"])}
            cache[cache_key] = coords
            return coords
    except Exception as e:
        print(f"ArcGIS SingleLine error for '{query}': {e}")

    # 4. Fallback: Nominatim (OpenStreetMap)
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "cy"},
            headers=NOMINATIM_HEADERS,
            timeout=15,
        )
        time.sleep(1.1)
        results = resp.json()
        if results:
            coords = {
                "lat": float(results[0]["lat"]),
                "lng": float(results[0]["lon"]),
            }
            cache[cache_key] = coords
            return coords
    except Exception as e:
        print(f"Nominatim error for '{query}': {e}")

    cache[cache_key] = None
    return None


def get_excel_links():
    try:
        resp, session = fetch_with_retry(GOV_PAGE_URL, timeout=25)
        soup = BeautifulSoup(resp.text, "html.parser")

        links = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if re.search(r"\.xlsx?(\?.*)?$", href, re.IGNORECASE):
                full_url = urljoin(GOV_PAGE_URL, href)
                if full_url not in seen:
                    seen.add(full_url)
                    text = a.get_text(" ", strip=True)
                    links.append((text, full_url))

        if links:
            return links, session
    except Exception as e:
        print(f"Προειδοποίηση στη σελίδα gov.cy: {e}")

    fallback = load_previous_sources()
    if fallback:
        print(f"Χρήση {len(fallback)} αποθηκευμένων links από προηγούμενη εκτέλεση.")
        return fallback, cffi_requests.Session(impersonate="chrome")

    raise RuntimeError(f"Δεν βρέθηκαν αρχεία Excel από {GOV_PAGE_URL}")


def guess_district_from_text(text):
    t = text.lower()
    for kw, dist in DISTRICT_KEYWORDS.items():
        if kw in t:
            return dist
    return ""


def normalize_col(col):
    return re.sub(r"\s+", " ", str(col)).strip().lower()


def find_col(columns, keywords):
    for col in columns:
        col_l = normalize_col(col)
        if any(k in col_l for k in keywords):
            return col
    return None


def read_excel_with_header_detection(content):
    sheets = pd.read_excel(content, sheet_name=None, header=None)
    frames = []
    for sheet_name, raw_df in sheets.items():
        header_idx = None
        for idx in range(min(15, len(raw_df))):
            row_vals = [normalize_col(v) for v in raw_df.iloc[idx].tolist()]
            if any("ημερομην" in v or "date" in v for v in row_vals) and any(
                "επίθετο" in v or "επιθετο" in v or "ονομα" in v or "όνομα" in v
                for v in row_vals
            ):
                header_idx = idx
                break
        if header_idx is None:
            continue
        df = raw_df.iloc[header_idx + 1 :].copy()
        df.columns = raw_df.iloc[header_idx].tolist()
        df["_sheet_name"] = str(sheet_name).strip()
        frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def clean_phone(val):
    if pd.isna(val):
        return ""
    s = str(val).split(".")[0]
    digits = re.sub(r"\D", "", s)
    if len(digits) == 8:
        return f"+357{digits}"
    return digits


def detect_district(pharm_tel, fallback_district):
    digits = re.sub(r"\D", "", pharm_tel)
    if digits.startswith("357"):
        digits = digits[3:]
    if len(digits) >= 2 and digits[:2] in PHONE_PREFIX_TO_DISTRICT:
        return PHONE_PREFIX_TO_DISTRICT[digits[:2]]
    return fallback_district or "Κύπρος"


def main():
    print(f"Έλεγχος σελίδας: {GOV_PAGE_URL}")
    links, session = get_excel_links()
    print(f"Βρέθηκαν {len(links)} αρχεία Excel.")

    now = datetime.now(CYPRUS_TZ)
    target_dates = {
        (now - timedelta(days=1)).strftime("%Y-%m-%d"),
        now.strftime("%Y-%m-%d"),
        (now + timedelta(days=1)).strftime("%Y-%m-%d"),
    }

    geocache = load_json_file(GEOCACHE_PATH)
    overrides = load_json_file(OVERRIDES_PATH)
    records = []
    used_sources = []

    for link_text, url in links:
        print(f"Λήψη: {link_text or url}")
        try:
            resp = session.get(url, headers=BROWSER_HEADERS, timeout=30)
            if resp.status_code != 200:
                resp, session = fetch_with_retry(url, timeout=30)
            df = read_excel_with_header_detection(BytesIO(resp.content))
        except Exception as e:
            print(f"  Παράλειψη λόγω σφάλματος: {e}")
            continue

        if df.empty:
            continue

        cols = list(df.columns)
        c_date = find_col(cols, ["ημερομην", "date"])
        c_am = find_col(cols, ["αμ", "α.μ."])
        c_surname = find_col(cols, ["επίθετο", "επιθετο", "surname"])
        c_firstname = find_col(cols, ["ονομα", "όνομα", "name"])
        c_address = find_col(cols, ["διεύθυνση", "διευθυνση", "address"])
        c_extra = find_col(cols, ["συμπληρωματ"])
        c_municipality = find_col(cols, ["δήμος", "δημος", "κοινότητα", "κοινοτητα"])
        c_phone_pharm = find_col(cols, ["φαρμακείου", "φαρμακειου", "pharmacy"])
        c_phone_home = find_col(cols, ["οικίας", "οικιας", "house", "home"])

        if not c_date or not c_surname:
            print(f"  Δεν βρέθηκαν οι αναμενόμενες στήλες: {cols}")
            continue

        df["_parsed_date"] = pd.to_datetime(
            df[c_date], dayfirst=True, errors="coerce"
        ).dt.strftime("%Y-%m-%d")
        filtered = df[df["_parsed_date"].isin(target_dates)].copy()
        if filtered.empty:
            continue

        used_sources.append(url)
        fallback_district = guess_district_from_text(f"{link_text} {url}")

        for _, row in filtered.iterrows():
            am = str(row[c_am]).split(".")[0].strip() if c_am and pd.notna(row[c_am]) else ""
            first = str(row[c_firstname]).strip() if c_firstname and pd.notna(row[c_firstname]) else ""
            last = str(row[c_surname]).strip() if c_surname and pd.notna(row[c_surname]) else ""
            full_name = f"{first} {last}".strip()

            address = str(row[c_address]).strip() if c_address and pd.notna(row[c_address]) else ""
            address_extra = str(row[c_extra]).strip() if c_extra and pd.notna(row[c_extra]) else ""
            municipality = str(row[c_municipality]).strip() if c_municipality and pd.notna(row[c_municipality]) else ""

            pharm_tel = clean_phone(row[c_phone_pharm]) if c_phone_pharm else ""
            home_tel = clean_phone(row[c_phone_home]) if c_phone_home else ""
            district = detect_district(pharm_tel, fallback_district or row.get("_sheet_name", ""))

            cache_key = f"am_{am}" if am else f"{address}_{municipality}".lower()
            coords = (
                geocode_address(cache_key, full_name, address, municipality, district, geocache, overrides)
                if address
                else None
            )

            records.append({
                "id": am,
                "date": row["_parsed_date"],
                "district": district,
                "municipality": municipality,
                "name": full_name,
                "address": address,
                "address_extra": address_extra,
                "pharmacy_phone": pharm_tel,
                "home_phone": home_tel,
                "lat": coords["lat"] if coords else None,
                "lng": coords["lng"] if coords else None,
            })

    save_geocache(geocache)

    output = {
        "updated_at": now.isoformat(),
        "source_page": GOV_PAGE_URL,
        "sources": used_sources,
        "count": len(records),
        "pharmacies": records,
    }

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Ολοκληρώθηκε! Αποθηκεύτηκαν {len(records)} φαρμακεία στο {OUTPUT_PATH}.")


if __name__ == "__main__":
    main()
