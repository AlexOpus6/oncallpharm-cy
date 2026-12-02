import json
import os
import re
import time
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pandas as pd
import requests

DATASET_API = "https://www.data.gov.cy/api/3/action/package_show?id=katalogos-diimereyonton-farmakeion"
GEOCACHE_PATH = "data/geocache.json"
OUTPUT_PATH = "data/pharmacies.json"
CYPRUS_TZ = ZoneInfo("Asia/Nicosia")

HEADERS = {
    "User-Agent": "OnCallPharmCY/1.0 (https://github.com/oncallpharm-cy)"
}

PHONE_PREFIX_TO_DISTRICT = {
    "22": "Λευκωσία",
    "23": "Αμμόχωστος",
    "24": "Λάρνακα",
    "25": "Λεμεσός",
    "26": "Πάφος",
}


def load_geocache():
    if os.path.exists(GEOCACHE_PATH):
        with open(GEOCACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_geocache(cache):
    os.makedirs(os.path.dirname(GEOCACHE_PATH), exist_ok=True)
    with open(GEOCACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def geocode_address(cache_key, address, municipality, district, cache):
    if cache_key in cache:
        return cache[cache_key]

    parts = [p for p in [address, municipality, district, "Cyprus"] if p]
    query = ", ".join(parts)
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "cy"},
            headers=HEADERS,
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
        print(f"Geocoding error for '{query}': {e}")

    cache[cache_key] = None
    return None


def get_latest_resource_url():
    resp = requests.get(DATASET_API, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    resources = data.get("result", {}).get("resources", [])

    valid = [
        r for r in resources
        if str(r.get("format", "")).upper() in ("CSV", "XLSX", "XLS")
    ]
    if not valid:
        raise RuntimeError("Δεν βρέθηκε αρχείο CSV/XLSX στο data.gov.cy")

    valid.sort(key=lambda r: r.get("last_modified") or r.get("created") or "", reverse=True)
    return valid[0]["url"], str(valid[0].get("format", "")).upper()


def load_all_sheets(url, fmt):
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    content = BytesIO(resp.content)

    if fmt in ("XLSX", "XLS"):
        sheets = pd.read_excel(content, sheet_name=None)
        frames = []
        for sheet_name, df in sheets.items():
            df["_sheet_name"] = str(sheet_name).strip()
            frames.append(df)
        return pd.concat(frames, ignore_index=True)

    try:
        df = pd.read_csv(content, encoding="utf-8-sig")
    except UnicodeDecodeError:
        content.seek(0)
        df = pd.read_csv(content, encoding="cp1253")
    df["_sheet_name"] = ""
    return df


def normalize_col(col):
    return re.sub(r"\s+", " ", str(col)).strip().lower()


def find_col(columns, keywords):
    for col in columns:
        col_l = normalize_col(col)
        if any(k in col_l for k in keywords):
            return col
    return None


def clean_phone(val):
    if pd.isna(val):
        return ""
    s = str(val).split(".")[0]
    digits = re.sub(r"\D", "", s)
    if len(digits) == 8:
        return f"+357{digits}"
    return digits


def detect_district(pharm_tel, sheet_name):
    digits = re.sub(r"\D", "", pharm_tel)
    if digits.startswith("357"):
        digits = digits[3:]
    if len(digits) >= 2 and digits[:2] in PHONE_PREFIX_TO_DISTRICT:
        return PHONE_PREFIX_TO_DISTRICT[digits[:2]]
    return sheet_name or "Κύπρος"


def main():
    print("Αναζήτηση επίσημης λίστας από data.gov.cy...")
    url, fmt = get_latest_resource_url()
    print(f"Λήψη ({fmt}): {url}")
    df = load_all_sheets(url, fmt)

    cols = list(df.columns)
    print("Στήλες αρχείου:", cols)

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
        raise RuntimeError(f"Αδυναμία αντιστοίχισης στηλών. Βρέθηκαν: {cols}")

    now = datetime.now(CYPRUS_TZ)
    target_dates = {
        (now - timedelta(days=1)).strftime("%Y-%m-%d"),
        now.strftime("%Y-%m-%d"),
        (now + timedelta(days=1)).strftime("%Y-%m-%d"),
    }

    df["_parsed_date"] = pd.to_datetime(df[c_date], dayfirst=True, errors="coerce").dt.strftime("%Y-%m-%d")
    filtered = df[df["_parsed_date"].isin(target_dates)].copy()

    geocache = load_geocache()
    records = []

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
        district = detect_district(pharm_tel, row.get("_sheet_name", ""))

        cache_key = f"am_{am}" if am else f"{address}_{municipality}".lower()
        coords = geocode_address(cache_key, address, municipality, district, geocache) if address else None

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
        "source": url,
        "count": len(records),
        "pharmacies": records,
    }

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Ολοκληρώθηκε! Αποθηκεύτηκαν {len(records)} φαρμακεία στο {OUTPUT_PATH}.")


if __name__ == "__main__":
    main()
