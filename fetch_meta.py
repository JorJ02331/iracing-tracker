import base64
import hashlib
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

HISTORY_PATH = Path("meta_history.json")
OUT_PATH = Path("meta.json")
MAX_STORED_SPLITS_PER_SERIES = 25
TOP_SPLITS_TO_SCORE = 5

SERIES_KEYWORDS = {
    "gt3-fixed": [("gt3", "fixed")],
    "gt3-sprint": [
        ("gt3", "sprint"),
        ("gt", "sprint", "simucube"),
        ("gt sprint",),
    ],
    "gt-endurance-3h": [("gt", "endurance")],
    "gt3-eu": [("gt3", "europe")],
    "gt3-am": [("gt3", "americas")],
    "gt3-ap": [("gt3", "asia")],
    "imsa-fixed": [("imsa", "fixed")],
    "imsa-endurance": [("imsa", "endurance")],
    "global-endurance": [("global", "endurance")],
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
        return bool(data)
    except Exception as exc:
        print(f"[iRacing Auth] Не удалось войти: {exc}")
        return False


def fetch_iracing_data_json(session: requests.Session, endpoint_url: str):
    resp = session.get(endpoint_url, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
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
    low = " ".join((season_name or "").lower().split())
    if not low:
        return None

    if "imsa" in low and "endurance" not in low:
        return "imsa-fixed" if "fixed" in low else "imsa-open"

    ordered_keys = [
        "gt3-fixed",
        "gt3-sprint",
        "gt-endurance-3h",
        "gt3-eu",
        "gt3-am",
        "gt3-ap",
        "imsa-endurance",
        "global-endurance",
    ]
    for sid in ordered_keys:
        word_groups = SERIES_KEYWORDS.get(sid, [])
        if any(all(word in low for word in group) for group in word_groups):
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


def score_split_entries(entries: list[dict], only_gt3: bool = False, sof_multiplier: float = 1.0) -> Counter:
    scores = Counter()
    for entry in entries:
        parsed = parse_entry(entry, only_gt3=only_gt3)
        if not parsed:
            continue
        car_name, pos = parsed

        weight = 1.0
        if pos == 1:
            weight += 6.0
        elif pos == 2:
            weight += 4.0
        elif pos == 3:
            weight += 2.0
        elif pos is not None and 4 <= pos <= 10:
            weight += 1.0

        scores[car_name] += weight * sof_multiplier
    return scores


def load_json_safe(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[Cache] Не удалось прочитать {path}: {exc}")
        return {}


def main() -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    rain_by_sid = fetch_upcoming_rain_by_series()

    previous_meta = load_json_safe(OUT_PATH)
    previous_series = previous_meta.get("series") if isinstance(previous_meta.get("series"), dict) else {}
    history_data = load_json_safe(HISTORY_PATH)
    stored_splits_by_sid: dict[str, dict] = (
        history_data.get("splits_by_series") if isinstance(history_data.get("splits_by_series"), dict) else {}
    )

    recent_data = fetch_json(RECENT_URL)
    items = recent_data if isinstance(recent_data, list) else recent_data.get("results") or recent_data.get("data") or []

    fresh_splits_by_sid: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        if not isinstance(item, dict):
            continue
        season_name = str(item.get("season_name") or item.get("series_name") or "")
        sid = detect_series_id(season_name)
        if sid:
            fresh_splits_by_sid[sid].append(item)

    # Обновляем сохранённый пул сплитов для серий, которые попали в текущий срез
    for sid, splits in fresh_splits_by_sid.items():
        series_pool = stored_splits_by_sid.get(sid) if isinstance(stored_splits_by_sid.get(sid), dict) else {}
        for sp in splits:
            sub_id = extract_subsession_id(sp)
            if not sub_id:
                continue
            sof = extract_sof(sp)
            season_name = str(sp.get("season_name") or sp.get("series_name") or sid)
            series_pool[sub_id] = {
                "subsession_id": sub_id,
                "sof": sof,
                "season_name": season_name,
                "seen_at": now_iso,
            }

        # Оставляем топ-N сплитов по SoF, чтобы история не разрасталась бесконечно
        ranked = sorted(
            series_pool.values(),
            key=lambda x: (float(x.get("sof") or 0.0), str(x.get("seen_at") or "")),
            reverse=True,
        )[:MAX_STORED_SPLITS_PER_SERIES]
        stored_splits_by_sid[sid] = {row["subsession_id"]: row for row in ranked}

    by_series_id: dict[str, dict] = dict(previous_series)
    all_known_sids = set(previous_series.keys()) | set(stored_splits_by_sid.keys())

    for sid in sorted(all_known_sids):
        only_gt3 = sid in MULTICLASS_SERIES_IDS
        pool_rows = list((stored_splits_by_sid.get(sid) or {}).values())
        fresh_count = len(fresh_splits_by_sid.get(sid, []))

        if not pool_rows:
            continue

        pool_rows.sort(
            key=lambda x: (float(x.get("sof") or 0.0), str(x.get("seen_at") or "")),
            reverse=True,
        )
        best_split = pool_rows[0]
        best_sub_id = str(best_split["subsession_id"])
        best_sof = float(best_split.get("sof") or 0.0)
        season_name = str(best_split.get("season_name") or sid)

        print(
            f"\n[{sid}] {season_name} -> best_subsession_id={best_sub_id}, "
            f"SoF={best_sof}, fresh_splits={fresh_count}, cached_splits={len(pool_rows)}, gt3_only={only_gt3}"
        )

        combined_scores = Counter()
        scored_splits_count = 0

        for row in pool_rows[:TOP_SPLITS_TO_SCORE]:
            sub_id = str(row["subsession_id"])
            sof_val = float(row.get("sof") or 0.0)
            sof_mult = max(0.5, sof_val / 2000.0) if sof_val > 0 else 1.0
            try:
                result_data = fetch_json(RESULT_URL_TEMPLATE.format(subsession_id=sub_id))
                entries = extract_entries(result_data)
                split_scores = score_split_entries(entries, only_gt3=only_gt3, sof_multiplier=sof_mult)
                if split_scores:
                    combined_scores.update(split_scores)
                    scored_splits_count += 1
            except Exception as exc:
                print(f"  Не удалось прочитать сессию {sub_id}: {exc}")

        if not combined_scores:
            print("  Не удалось прочитать подходящие машины — оставляем предыдущие данные (если были).")
            continue

        top_three = [car for car, _ in combined_scores.most_common(3)]
        rounded_scores = {car: round(pts, 1) for car, pts in combined_scores.most_common(10)}
        print("  Топ-3:", top_three)

        rain_info = rain_by_sid.get(sid, {})
        prev_entry = by_series_id.get(sid, {})

        by_series_id[sid] = {
            "season_name": season_name,
            "subsession_id": best_sub_id,
            "strength_of_field": best_sof,
            "splits_sampled": scored_splits_count,
            "top_3": top_three,
            "scores": rounded_scores,
            "last_seen_at": now_iso if fresh_count > 0 else prev_entry.get("last_seen_at", now_iso),
            "rain_chance": rain_info.get("rain_chance", prev_entry.get("rain_chance")),
            "rain_slot_time": rain_info.get("slot_time", prev_entry.get("rain_slot_time")),
        }

    if not by_series_id:
        print("Пока нет данных ни по одной серии.")
        return

    HISTORY_PATH.write_text(
        json.dumps(
            {
                "updated_at": now_iso,
                "splits_by_series": stored_splits_by_sid,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    payload = {
        "updated_at": now_iso,
        "series": by_series_id,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nСохранено в {OUT_PATH.resolve()}")


if __name__ == "__main__":
    main()
