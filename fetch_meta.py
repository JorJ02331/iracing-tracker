import hashlib
import base64
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
import requests

RECENT_URL = "https://iracing6-backend.herokuapp.com/api/sessionData/resultsrecent?limit=200"
RESULT_URL_TEMPLATE = "https://iracing6-backend.herokuapp.com/api/sessionData/results/{subsession_id}"

IRACING_AUTH_URL = "https://members-ng.iracing.com/auth"
IRACING_RACE_GUIDE_URL = "https://members-ng.iracing.com/data/season/race_guide"

SERIES_MAP = {
    "gt3-sprint": ["gt3 sprint"],
    "gt3-fixed": ["gt3 challenge fixed", "gt3 challenge - fixed", "gt3 fixed"],
    "gt-endurance-3h": ["gt endurance series", "gt endurance"],
    "gt3-eu": [
        "gt3 regional tour - europe",
        "gt3 regional tour by sensithaptics - europe",
        "gt3 regional tour by sensit! - europe",
        "gt3 europe",
    ],
    "gt3-am": [
        "gt3 regional tour - americas",
        "gt3 regional tour by sensithaptics - americas",
        "gt3 regional tour by sensit! - americas",
        "gt3 americas",
    ],
    "gt3-ap": [
        "gt3 regional tour - asia pacific",
        "gt3 regional tour by sensithaptics-asia pacific",
        "gt3 regional tour by sensithaptics - asia pacific",
        "gt3 regional tour by sensit! - asiapacific",
        "gt3 asia pacific",
    ],
    "imsa-open": ["imsa iracing series"],
    "imsa-fixed": ["imsa iracing series fixed", "imsa iracing series - fixed", "imsa fixed"],
    "imsa-endurance": ["imsa endurance series", "imsa endurance"],
    "global-endurance": ["global endurance tour", "global endurance"],
}

MULTICLASS_SERIES_IDS = {
    "imsa-open",
    "imsa-fixed",
    "imsa-endurance",
    "global-endurance",
}

CAR_NAMES = {
    132: "BMW M4",
    220: "Lamborghini",
    184: "Corvette",
    194: "Acura",
    188: "McLaren",
    156: "Mercedes",
    169: "Porsche",
    176: "Audi",
    173: "Ferrari",
    206: "Aston",
    185: "Ford",
}

GT3_CAR_IDS = set(CAR_NAMES.keys())

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://iracingdata.com",
    "Referer": "https://iracingdata.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


def fetch_json(url: str):
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.json()


def encode_iracing_password(email: str, password: str) -> str:
    # Официальный формат хэширования пароля для /auth в iRacing Data API
    normalized_email = email.strip().lower()
    digest = hashlib.sha256((password + normalized_email).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("utf-8")


def login_iracing(session: requests.Session, email: str, password: str) -> bool:
    payload = {
        "email": email.strip(),
        "password": encode_iracing_password(email, password),
    }
    try:
        resp = session.post(IRACING_AUTH_URL, json=payload, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("authcode"):
            return True
        # В части ответов auth приходит без authcode при успехе или с authcode
        return bool(data)
    except Exception as exc:
        print(f"[iRacing Auth] Не удалось войти: {exc}")
        return False


def fetch_iracing_data_json(session: requests.Session, endpoint_url: str):
    resp = session.get(endpoint_url, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    # iRacing /data/* часто возвращает {"link": "https://...s3..."} вместо прямого JSON
    if isinstance(payload, dict) and isinstance(payload.get("link"), str):
        s3_resp = requests.get(payload["link"], timeout=20)
        s3_resp.raise_for_status()
        return s3_resp.json()
    return payload


def extract_rain_from_session_obj(obj: dict) -> int | None:
    if not isinstance(obj, dict):
        return None

    direct_keys = (
        "chance_of_precipitation",
        "precipitation_chance",
        "precip_chance",
        "rain_chance",
    )
    for k in direct_keys:
        val = obj.get(k)
        if isinstance(val, (int, float)):
            return int(round(float(val)))

    for nested_key in ("weather", "forecast", "weather_forecast", "track_weather"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            for k in direct_keys:
                val = nested.get(k)
                if isinstance(val, (int, float)):
                    return int(round(float(val)))
        elif isinstance(nested, list) and nested:
            first = nested[0]
            if isinstance(first, dict):
                for k in direct_keys:
                    val = first.get(k)
                    if isinstance(val, (int, float)):
                        return int(round(float(val)))

    return None


def extract_start_time_str(obj: dict) -> str | None:
    if not isinstance(obj, dict):
        return None
    for k in ("start_time", "session_start_time", "race_start_time", "launch_time"):
        val = obj.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def fetch_upcoming_rain_by_series() -> dict[str, dict]:
    email = os.environ.get("IRACING_EMAIL", "").strip()
    password = os.environ.get("IRACING_PASSWORD", "").strip()
    if not email or not password:
        print("[Weather] Секреты IRACING_EMAIL / IRACING_PASSWORD не заданы — пропускаем прогноз погоды.")
        return {}

    session = requests.Session()
    session.headers.update({"User-Agent": "iRacingTrackerBot/1.0"})

    if not login_iracing(session, email, password):
        return {}

    try:
        guide = fetch_iracing_data_json(session, IRACING_RACE_GUIDE_URL)
    except Exception as exc:
        print(f"[Weather] Ошибка при чтении race_guide: {exc}")
        return {}

    sessions_list = []
    if isinstance(guide, dict):
        for key in ("sessions", "race_guide", "seasons", "data", "results"):
            val = guide.get(key)
            if isinstance(val, list):
                sessions_list = val
                break
    elif isinstance(guide, list):
        sessions_list = guide

    now_utc = datetime.now(timezone.utc)
    rain_by_sid: dict[str, dict] = {}

    for item in sessions_list:
        if not isinstance(item, dict):
            continue
        series_title = str(
            item.get("series_name")
            or item.get("season_name")
            or item.get("series_short_name")
            or ""
        )
        sid = detect_series_id(series_title)
        if not sid:
            continue

        rain_pct = extract_rain_from_session_obj(item)
        start_str = extract_start_time_str(item)

        # Берём ближайший слот (если уже записан — оставляем более ранний по времени старта)
        existing = rain_by_sid.get(sid)
        should_replace = existing is None
        if not should_replace and start_str and existing.get("slot_time_raw"):
            should_replace = start_str < existing["slot_time_raw"]

        if should_replace:
            rain_by_sid[sid] = {
                "rain_chance": rain_pct,
                "slot_time": start_str,
                "slot_time_raw": start_str,
            }

    print(f"[Weather] Получен прогноз слотов для серий: {list(rain_by_sid.keys())}")
    return rain_by_sid


def detect_series_id(season_name: str) -> str | None:
    low = (season_name or "").lower()
    ordered_keys = [
        "imsa-fixed",
        "imsa-endurance",
        "imsa-open",
        "gt3-fixed",
        "gt3-sprint",
        "gt-endurance-3h",
        "gt3-eu",
        "gt3-am",
        "gt3-ap",
        "global-endurance",
    ]
    for sid in ordered_keys:
        keywords = SERIES_MAP.get(sid, [])
        if any(kw in low for kw in keywords):
            return sid
    return None


def extract_subsession_id(item: dict) -> str | None:
    for key in ("subsession_id", "subsessionId", "id"):
        if key in item and item[key] is not None:
            return str(item[key])
    return None


def extract_sof(item: dict) -> float:
    for key in ("event_strength_of_field", "strength_of_field", "sof"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0


def extract_entries(result_data) -> list[dict]:
    if isinstance(result_data, list):
        return [x for x in result_data if isinstance(x, dict)]
    if not isinstance(result_data, dict):
        return []

    res_field = result_data.get("results")
    if isinstance(res_field, list) and res_field:
        chosen_session = None
        for sess in reversed(res_field):
            if isinstance(sess, dict):
                sname = str(sess.get("simsession_name") or sess.get("simsession_type_name") or "").upper()
                if "RACE" in sname:
                    chosen_session = sess
                    break
        if chosen_session is None:
            for sess in reversed(res_field):
                if isinstance(sess, dict):
                    chosen_session = sess
                    break

        if isinstance(chosen_session, dict):
            for key in ("results", "rows", "entries", "drivers", "data"):
                val = chosen_session.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]

    for key in ("results", "rows", "entries", "drivers", "data"):
        val = result_data.get(key)
        if isinstance(val, list) and val and isinstance(val[0], dict) and ("car_id" in val[0] or "livery" in val[0]):
            return val

    return []


def parse_entry(entry: dict, only_gt3: bool = False) -> tuple[str, int | None] | None:
    livery = entry.get("livery") if isinstance(entry.get("livery"), dict) else {}
    car_id = entry.get("car_id")
    if car_id is None:
        car_id = livery.get("car_id")
    if car_id is None:
        return None

    car_num = int(car_id) if str(car_id).isdigit() else car_id
    if only_gt3 and car_num not in GT3_CAR_IDS:
        return None

    car_label = CAR_NAMES.get(car_num, f"Car ID {car_id}")

    pos = entry.get("finish_position_in_class") if only_gt3 else entry.get("finish_position")
    if pos is None:
        pos = entry.get("finish_position") if only_gt3 else entry.get("finish_position_in_class")
    try:
        pos_int = int(pos) if pos is not None else None
    except (ValueError, TypeError):
        pos_int = None

    return car_label, pos_int


def score_split_entries(entries: list[dict], only_gt3: bool = False) -> Counter:
    scores = Counter()
    for entry in entries:
        parsed = parse_entry(entry, only_gt3=only_gt3)
        if not parsed:
            continue
        car_name, pos = parsed

        weight = 1
        if pos == 1:
            weight += 6
        elif pos == 2:
            weight += 4
        elif pos == 3:
            weight += 2
        elif pos is not None and 4 <= pos <= 10:
            weight += 1

        scores[car_name] += weight
    return scores


def main() -> None:
    rain_by_sid = fetch_upcoming_rain_by_series()

    recent_data = fetch_json(RECENT_URL)
    items = recent_data if isinstance(recent_data, list) else recent_data.get("results") or recent_data.get("data") or []

    grouped_splits: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        if not isinstance(item, dict):
            continue
        season_name = str(item.get("season_name") or item.get("series_name") or "")
        sid = detect_series_id(season_name)
        if sid:
            grouped_splits[sid].append(item)

    if not grouped_splits:
        print("В resultsrecent пока нет серий из SERIES_MAP.")
        return

    by_series_id = {}
    for sid, splits in grouped_splits.items():
        only_gt3 = sid in MULTICLASS_SERIES_IDS
        best_split = max(splits, key=extract_sof)
        sub_id = extract_subsession_id(best_split)
        sof = extract_sof(best_split)
        season_name = str(best_split.get("season_name") or best_split.get("series_name") or sid)

        print(f"\n[{sid}] {season_name} -> subsession_id={sub_id}, SoF={sof}, splits_found={len(splits)}, gt3_only={only_gt3}")
        if not sub_id:
            continue

        result_data = fetch_json(RESULT_URL_TEMPLATE.format(subsession_id=sub_id))
        entries = extract_entries(result_data)
        scores = score_split_entries(entries, only_gt3=only_gt3)
        if not scores:
            print("  Не удалось прочитать подходящие машины из сессии.")
            continue

        top_three = [car for car, _ in scores.most_common(3)]
        print("  Топ-3:", top_three)

        rain_info = rain_by_sid.get(sid, {})
        by_series_id[sid] = {
            "season_name": season_name,
            "subsession_id": sub_id,
            "strength_of_field": sof,
            "top_3": top_three,
            "scores": dict(scores.most_common(10)),
            "rain_chance": rain_info.get("rain_chance"),
            "rain_slot_time": rain_info.get("slot_time"),
        }

    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "series": by_series_id,
    }
    out_path = Path("meta.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nСохранено в {out_path.resolve()}")


if __name__ == "__main__":
    main()
