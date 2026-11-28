from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RANK_TIERS = ["gold_plus", "emerald_plus", "master_plus"]
LANES = ["top", "jungle", "middle", "bottom", "support"]

HEALTHY_ANALYSED = {
    "gold_plus": 450_000,
    "emerald_plus": 250_000,
    "master_plus": 35_000,
}

DETAIL_MIN_PR = {
    "gold_plus": 0.45,
    "emerald_plus": 0.45,
    "master_plus": 0.45,
}

DETAIL_MIN_GAMES = {
    "gold_plus": 120,
    "emerald_plus": 80,
    "master_plus": 30,
}

TIER_CODES = {
    1: "S+",
    2: "S",
    3: "S-",
    4: "A+",
    5: "A",
    6: "A-",
    7: "B+",
    8: "B",
    9: "B-",
    10: "C+",
    11: "C",
    12: "C-",
    13: "D+",
    14: "D",
    15: "D-",
}


def fetch_text(url: str, timeout: int = 20, retries: int = 3) -> str:
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1) + random.uniform(0.1, 0.5))
                continue
            break
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.7 * (attempt + 1) + random.uniform(0.1, 0.4))
                continue
            break
    raise RuntimeError(f"GET failed for {url}: {last_err}")


def fetch_json(url: str, timeout: int = 20) -> Any:
    return json.loads(fetch_text(url, timeout=timeout))


def load_gzip_bundle(path: Path | None) -> dict[str, Any] | None:
    if not path or not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and "tier_lanes" in data:
            return data
    except Exception as exc:
        print(f"[warn] Failed to read bundle {path}: {exc}", file=sys.stderr)
    return None


def extract_qwik_objs(html: str) -> list[Any]:
    marker = 'type="qwik/json"'
    start_tag = html.find(marker)
    if start_tag == -1:
        raise ValueError("Missing qwik/json script tag")
    gt = html.find(">", start_tag)
    if gt == -1:
        raise ValueError("Malformed qwik/json opening tag")
    end_tag = html.find("</script>", gt + 1)
    if end_tag == -1:
        raise ValueError("Missing qwik/json closing tag")
    parsed = json.loads(html[gt + 1 : end_tag])
    objs = parsed.get("objs")
    if not isinstance(objs, list):
        raise ValueError("Missing objs array in qwik/json")
    return objs


def resolve_qwik_ref(objs: list[Any], val: Any) -> Any:
    current = val
    for _ in range(4):
        if not isinstance(current, str):
            return current
        clean = current.lstrip("".join(chr(c) for c in range(0x20)))
        if not clean or len(clean) > 5 or not clean.isascii() or not clean.isalnum():
            return current
        try:
            idx = int(clean, 36)
        except ValueError:
            return current
        if idx < 0 or idx >= len(objs):
            return current
        nxt = objs[idx]
        if isinstance(nxt, str):
            return nxt
        current = nxt
    return current


def qwik_float(objs: list[Any], val: Any) -> float | None:
    if val is None:
        return None
    v = resolve_qwik_ref(objs, val)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def qwik_int(objs: list[Any], val: Any) -> int | None:
    if val is None:
        return None
    v = resolve_qwik_ref(objs, val)
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float):
        return max(0, int(round(v)))
    if isinstance(v, str):
        try:
            return max(0, int(float(v)))
        except ValueError:
            return None
    return None


def decode_tier_label(objs: list[Any], val: Any) -> str:
    if val is not None:
        v = resolve_qwik_ref(objs, val)
        if isinstance(v, str) and v and not v.isdigit():
            return v
    code = qwik_int(objs, val) or 0
    return TIER_CODES.get(code, "—")


def parse_tierlist_qwik(
    html: str, patch: str, tier: str, lane: str, fetched_at: int
) -> dict[str, Any]:
    objs = extract_qwik_objs(html)
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        if not ("cid" in obj and "avgWr" in obj and "analysed" in obj):
            continue
        cid_map = resolve_qwik_ref(objs, obj.get("cid"))
        if not isinstance(cid_map, dict) or not cid_map:
            continue

        avg_wr = qwik_float(objs, obj.get("avgWr"))
        if avg_wr is None:
            avg_wr = 51.5
        analysed = qwik_int(objs, obj.get("analysed")) or 0
        entries = []
        for cid_str, raw_entry in cid_map.items():
            try:
                cid = int(cid_str)
            except ValueError:
                continue
            e_map = resolve_qwik_ref(objs, raw_entry)
            if not isinstance(e_map, dict):
                continue
            wr = qwik_float(objs, e_map.get("wr"))
            if wr is None:
                wr = 50.0
            games = qwik_int(objs, e_map.get("games"))
            if games is None:
                games = qwik_int(objs, e_map.get("n")) or 0
            pr = qwik_float(objs, e_map.get("pr")) or 0.0
            br = qwik_float(objs, e_map.get("br")) or 0.0
            pbi = qwik_float(objs, e_map.get("pbi")) or 0.0
            avg_wr_delta = qwik_float(objs, e_map.get("avgWrDelta"))
            if avg_wr_delta is None:
                avg_wr_delta = wr - avg_wr
            pct_lane = qwik_float(objs, e_map.get("pctLane"))
            if pct_lane is None:
                pct_lane = 100.0
            rank = qwik_int(objs, e_map.get("rank"))
            if rank is None:
                rank = 999
            tier_label = decode_tier_label(objs, e_map.get("tier"))

            entries.append(
                {
                    "cid": cid,
                    "lane": lane,
                    "rank": rank,
                    "tier": tier_label,
                    "wr": round(wr, 3),
                    "avg_wr_delta": round(avg_wr_delta, 3),
                    "pr": round(pr, 3),
                    "br": round(br, 3),
                    "pbi": round(pbi, 2),
                    "games": games,
                    "pct_lane": round(pct_lane, 2),
                }
            )

        entries.sort(key=lambda e: e["rank"])
        return {
            "patch": patch,
            "tier": tier,
            "lane": lane,
            "avg_wr": round(avg_wr, 3),
            "analysed": analysed,
            "fetched_at": fetched_at,
            "entries": entries,
        }

    raise ValueError(f"Could not locate tierlist cid object ({tier}/{lane})")


def parse_build_qwik(html: str) -> dict[str, Any]:
    objs = extract_qwik_objs(html)
    wr = 50.0
    avg_wr = 51.5
    total_games = 0
    damage = None
    phase_curve = None
    enemy_by_lane: dict[str, list[dict[str, Any]]] = {}

    for obj in objs:
        if not isinstance(obj, dict):
            continue

        if "damage" in obj and "wr" in obj and "n" in obj:
            v = qwik_float(objs, obj.get("wr"))
            if v is not None:
                wr = v
            v = qwik_float(objs, obj.get("avgWr"))
            if v is not None:
                avg_wr = v
            g = qwik_int(objs, obj.get("n"))
            if g is not None:
                total_games = g
            dmg_map = resolve_qwik_ref(objs, obj.get("damage"))
            if isinstance(dmg_map, dict):
                phys = qwik_float(objs, dmg_map.get("physical")) or 0.0
                mag = qwik_float(objs, dmg_map.get("magic")) or 0.0
                tr = qwik_float(objs, dmg_map.get("true")) or 0.0
                if phys + mag + tr > 1.0:
                    damage = {
                        "physical": round(phys, 2),
                        "magic": round(mag, 2),
                        "true_dmg": round(tr, 2),
                    }

        if phase_curve is None and "time" in obj and "timeWin" in obj:
            tm = resolve_qwik_ref(objs, obj.get("time"))
            wm = resolve_qwik_ref(objs, obj.get("timeWin"))
            if isinstance(tm, dict) and isinstance(wm, dict):

                def bucket_wr(keys: list[str]) -> float | None:
                    g_sum = 0.0
                    w_sum = 0.0
                    for k in keys:
                        g_v = qwik_float(objs, tm.get(k))
                        w_v = qwik_float(objs, wm.get(k))
                        if g_v is not None and w_v is not None:
                            g_sum += g_v
                            w_sum += w_v
                    return round((w_sum / g_sum) * 100.0, 3) if g_sum >= 10.0 else None

                e = bucket_wr(["1", "2"])
                m = bucket_wr(["3", "4"])
                l = bucket_wr(["5", "6", "7"])
                if e is not None and m is not None and l is not None:
                    phase_curve = {"early": e, "mid": m, "late": l}

        if not enemy_by_lane and "enemy" in obj and "header" in obj:
            enemy_map = resolve_qwik_ref(objs, obj.get("enemy"))
            if isinstance(enemy_map, dict):
                for lane in LANES:
                    rows_arr = resolve_qwik_ref(objs, enemy_map.get(lane))
                    if not isinstance(rows_arr, list):
                        continue
                    parsed_rows = []
                    for row_ref in rows_arr:
                        cols = resolve_qwik_ref(objs, row_ref)
                        if not isinstance(cols, list) or len(cols) < 5:
                            continue
                        opp_cid = qwik_int(objs, cols[0])
                        if opp_cid is None:
                            continue
                        m_wr = qwik_float(objs, cols[1])
                        d1 = qwik_float(objs, cols[2]) or 0.0
                        d2 = qwik_float(objs, cols[3])
                        pct = qwik_float(objs, cols[4]) or 0.0
                        parsed_rows.append(
                            {
                                "opponent_cid": opp_cid,
                                "wr": round(m_wr if m_wr is not None else 50.0, 2),
                                "delta1": round(d1, 2),
                                "delta2": round(d2 if d2 is not None else d1, 2),
                                "pct": round(pct, 2),
                            }
                        )
                    if parsed_rows:
                        enemy_by_lane[lane] = parsed_rows

    return {
        "wr": round(wr, 3),
        "avg_wr": round(avg_wr, 3),
        "total_games": total_games,
        "damage": damage,
        "phase_curve": phase_curve,
        "enemy_by_lane": enemy_by_lane,
    }


def normalize_lane(s: str) -> str | None:
    low = s.strip().lower()
    if low == "top":
        return "top"
    if low in ("jungle", "jg", "jng"):
        return "jungle"
    if low in ("middle", "mid"):
        return "middle"
    if low in ("bottom", "bot", "adc"):
        return "bottom"
    if low in ("support", "sup", "supp", "utility"):
        return "support"
    return None


def parse_synergy_json(body: str) -> dict[str, list[dict[str, Any]]]:
    val = json.loads(body)
    team_map = val.get("team")
    if not isinstance(team_map, dict):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for lane_str, raw_rows in team_map.items():
        lane = normalize_lane(lane_str)
        if not lane or not isinstance(raw_rows, list):
            continue
        rows = []
        for cols in raw_rows:
            if not isinstance(cols, list) or len(cols) < 5:
                continue
            try:
                ally_cid = int(cols[0])
            except (TypeError, ValueError):
                continue
            wr = float(cols[1]) if isinstance(cols[1], (int, float)) else 50.0
            d1 = float(cols[2]) if isinstance(cols[2], (int, float)) else 0.0
            d2 = float(cols[3]) if isinstance(cols[3], (int, float)) else d1
            pct = float(cols[4]) if isinstance(cols[4], (int, float)) else 0.0
            if len(cols) > 5 and isinstance(cols[5], (int, float)):
                games = max(0, int(round(cols[5])))
            else:
                games = max(0, int(round(pct * 100.0)))
            rows.append(
                {
                    "ally_cid": ally_cid,
                    "wr": round(wr, 2),
                    "delta1": round(d1, 2),
                    "delta2": round(d2, 2),
                    "pct": round(pct, 2),
                    "games": games,
                }
            )
        if rows:
            out[lane] = rows
    return out


def fetch_ddragon_champions() -> tuple[str, str, list[dict[str, Any]]]:
    versions = fetch_json("https://ddragon.leagueoflegends.com/api/versions.json")
    if not isinstance(versions, list) or not versions:
        raise RuntimeError("Empty Data Dragon versions list")
    version = str(versions[0])
    parts = version.split(".")
    patch = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else version

    en_data = fetch_json(
        f"https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json"
    )["data"]
    try:
        ru_data = fetch_json(
            f"https://ddragon.leagueoflegends.com/cdn/{version}/data/ru_RU/champion.json"
        )["data"]
    except Exception:
        ru_data = en_data

    champions = []
    for champ_id, item in en_data.items():
        cid = int(item["key"])
        ru_item = ru_data.get(champ_id, item)
        info = item.get("info", {})
        champions.append(
            {
                "cid": cid,
                "id": champ_id,
                "slug": champ_id.lower(),
                "name_en": item.get("name", champ_id),
                "name_ru": ru_item.get("name", item.get("name", champ_id)),
                "tags": item.get("tags", []),
                "attack": int(info.get("attack", 5)),
                "defense": int(info.get("defense", 5)),
                "magic": int(info.get("magic", 5)),
                "icon_url": None,
            }
        )
    champions.sort(key=lambda c: c["name_en"].lower())
    return version, patch, champions


def blend_with_previous_patch(
    tier_lanes: dict[tuple[str, str], dict[str, Any]],
    prev_patch_bundle: dict[str, Any] | None,
) -> bool:
    if not prev_patch_bundle:
        return False
    prev_map = {
        (s["tier"], s["lane"]): s
        for s in prev_patch_bundle.get("tier_lanes", [])
        if isinstance(s, dict)
    }
    any_blended = False
    for tier in RANK_TIERS:
        threshold = HEALTHY_ANALYSED[tier]
        for lane in LANES:
            cur = tier_lanes.get((tier, lane))
            prev = prev_map.get((tier, lane))
            if not cur or not prev:
                continue
            if cur["analysed"] >= threshold:
                continue
            any_blended = True
            w_new = max(0.0, min(1.0, cur["analysed"] / float(threshold)))
            w_prev = 1.0 - w_new

            by_cid = {e["cid"]: dict(e) for e in cur["entries"]}
            for pe in prev.get("entries", []):
                cid = pe["cid"]
                if cid in by_cid:
                    ce = by_cid[cid]
                    g_new = float(ce["games"])
                    g_prev = float(pe["games"]) * w_prev
                    denom = max(1.0, g_new + g_prev)
                    ce["wr"] = round((ce["wr"] * g_new + pe["wr"] * g_prev) / denom, 3)
                    ce["pr"] = round(ce["pr"] * w_new + pe["pr"] * w_prev, 3)
                    ce["br"] = round(ce["br"] * w_new + pe["br"] * w_prev, 3)
                    ce["pbi"] = round(ce["pbi"] * w_new + pe["pbi"] * w_prev, 2)
                    ce["games"] = int(round(g_new + g_prev))
                else:
                    carried = dict(pe)
                    carried["games"] = int(round(float(pe["games"]) * w_prev))
                    carried["pr"] = round(float(pe["pr"]) * w_prev, 3)
                    by_cid[cid] = carried

            merged = sorted(by_cid.values(), key=lambda e: e["rank"])
            cur["entries"] = merged
            cur["avg_wr"] = round(cur["avg_wr"] * w_new + prev["avg_wr"] * w_prev, 3)
            cur["analysed"] = int(cur["analysed"] + round(float(prev["analysed"]) * w_prev))
    return any_blended


def fetch_single_detail(
    patch: str, tier: str, champ: dict[str, Any], lane: str
) -> dict[str, Any] | None:
    slug = champ["slug"]
    build_url = f"https://lolalytics.com/lol/{slug}/build/?lane={lane}&tier={tier}"
    syn_url = (
        f"https://a1.lolalytics.com/mega/?ep=build-team&v=1&patch={patch}"
        f"&c={slug}&lane={lane}&tier={tier}&queue=ranked&region=all"
    )
    time.sleep(random.uniform(0.08, 0.22))
    try:
        build_html = fetch_text(build_url, timeout=22, retries=3)
        parsed = parse_build_qwik(build_html)
    except Exception:
        return None

    ally_by_lane: dict[str, list[dict[str, Any]]] = {}
    try:
        syn_body = fetch_text(syn_url, timeout=18, retries=2)
        ally_by_lane = parse_synergy_json(syn_body)
    except Exception:
        ally_by_lane = {}

    return {
        "cid": champ["cid"],
        "lane": lane,
        "tier": tier,
        "patch": patch,
        "wr": parsed["wr"],
        "avg_wr": parsed["avg_wr"],
        "total_games": parsed["total_games"],
        "damage": parsed["damage"],
        "phase_curve": parsed["phase_curve"],
        "enemy_by_lane": parsed["enemy_by_lane"],
        "ally_by_lane": ally_by_lane,
        "fetched_at": int(time.time()),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, default=Path("out"))
    parser.add_argument("--prev-latest", type=Path, default=None)
    parser.add_argument("--prev-patch", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    now = int(time.time())
    prev_latest = load_gzip_bundle(args.prev_latest)
    prev_patch_bundle = load_gzip_bundle(args.prev_patch)

    print("[1/4] Fetching Data Dragon patch and champion list...")
    version, patch, champions = fetch_ddragon_champions()
    if len(champions) < 150:
        raise RuntimeError(f"Unexpectedly low champion count: {len(champions)}")
    champ_by_cid = {c["cid"]: c for c in champions}
    print(f"      Patch {patch} (DDragon {version}), {len(champions)} champions")

    patch_changed = bool(prev_latest and prev_latest.get("patch") and prev_latest["patch"] != patch)
    if patch_changed:
        print(f"      Patch transition detected: {prev_latest['patch']} -> {patch}")
        prev_patch_bundle = prev_latest
    previous_patch_name = prev_patch_bundle.get("patch") if prev_patch_bundle else None
    if previous_patch_name == patch:
        previous_patch_name = None

    print("[2/4] Fetching 15 LoLalytics tierlists (Gold+, Emerald+, Master+)...")
    tier_lanes: dict[tuple[str, str], dict[str, Any]] = {}
    prev_latest_tiers = {
        (s["tier"], s["lane"]): s
        for s in (prev_latest.get("tier_lanes", []) if prev_latest and not patch_changed else [])
    }

    for tier in RANK_TIERS:
        for lane in LANES:
            url = f"https://lolalytics.com/lol/tierlist/?lane={lane}&tier={tier}"
            try:
                html = fetch_text(url, timeout=22, retries=3)
                snap = parse_tierlist_qwik(html, patch, tier, lane, now)
                if len(snap["entries"]) < 25 or not (44.0 <= snap["avg_wr"] <= 58.0):
                    raise ValueError(
                        f"Suspicious tierlist stats: entries={len(snap['entries'])}, avg_wr={snap['avg_wr']}"
                    )
                tier_lanes[(tier, lane)] = snap
                print(
                    f"      OK {tier:12s} {lane:7s} -> {len(snap['entries']):3d} champs, {snap['analysed']} games"
                )
            except Exception as exc:
                fallback = prev_latest_tiers.get((tier, lane))
                if fallback:
                    print(
                        f"      [warn] {tier}/{lane} failed ({exc}); reusing previous same-patch tierlist",
                        file=sys.stderr,
                    )
                    tier_lanes[(tier, lane)] = fallback
                else:
                    raise RuntimeError(f"Tierlist fetch failed for {tier}/{lane}: {exc}") from exc
            time.sleep(0.18)

    if len(tier_lanes) != len(RANK_TIERS) * len(LANES):
        raise RuntimeError(f"Incomplete tierlist matrix: {len(tier_lanes)}/15")

    blended = blend_with_previous_patch(tier_lanes, prev_patch_bundle)
    if blended:
        print(f"      Applied previous-patch blending with patch {previous_patch_name}")

    detail_tasks: list[tuple[str, dict[str, Any], str]] = []
    seen_keys: set[tuple[str, int, str]] = set()
    for (tier, lane), snap in tier_lanes.items():
        min_pr = DETAIL_MIN_PR[tier]
        min_games = DETAIL_MIN_GAMES[tier]
        for entry in snap["entries"]:
            cid = entry["cid"]
            if entry["pr"] < min_pr or entry["games"] < min_games:
                continue
            champ = champ_by_cid.get(cid)
            if not champ:
                continue
            key = (tier, cid, lane)
            if key not in seen_keys:
                seen_keys.add(key)
                detail_tasks.append((tier, champ, lane))

    print(f"[3/4] Fetching {len(detail_tasks)} champion matchup & synergy detail pages...")
    prev_same_details = {
        (d["tier"], d["cid"], d["lane"]): d
        for d in (prev_latest.get("details", []) if prev_latest and not patch_changed else [])
    }
    prev_patch_details = {
        (d["tier"], d["cid"], d["lane"]): d
        for d in (prev_patch_bundle.get("details", []) if prev_patch_bundle else [])
    }

    details_map: dict[tuple[str, int, str], dict[str, Any]] = {}
    fetched_fresh = 0
    reused_prev = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        fut_to_key = {
            pool.submit(fetch_single_detail, patch, tier, champ, lane): (tier, champ["cid"], lane)
            for tier, champ, lane in detail_tasks
        }
        done_count = 0
        for fut in concurrent.futures.as_completed(fut_to_key):
            key = fut_to_key[fut]
            done_count += 1
            res = fut.result()
            if res and (res["enemy_by_lane"] or res["ally_by_lane"]):
                if res["total_games"] < 20 and key in prev_patch_details:
                    details_map[key] = prev_patch_details[key]
                    reused_prev += 1
                else:
                    details_map[key] = res
                    fetched_fresh += 1
            else:
                fb = prev_same_details.get(key) or prev_patch_details.get(key)
                if fb:
                    details_map[key] = fb
                    reused_prev += 1
            if done_count % 100 == 0 or done_count == len(detail_tasks):
                print(
                    f"      Progress: {done_count}/{len(detail_tasks)} "
                    f"(fresh={fetched_fresh}, fallback={reused_prev})"
                )

    min_acceptable_details = max(80, int(len(detail_tasks) * 0.50))
    if len(details_map) < min_acceptable_details:
        raise RuntimeError(
            f"Too few champion details collected: {len(details_map)} < {min_acceptable_details}. "
            "Aborting publish to keep existing `latest` intact."
        )

    print("[4/4] Writing compressed bundle.json.gz and meta.json...")
    snapshot_id = f"{patch}-{now}"
    ordered_tiers = [tier_lanes[(t, l)] for t in RANK_TIERS for l in LANES]
    ordered_details = [
        details_map[k] for k in sorted(details_map.keys(), key=lambda x: (x[0], x[2], x[1]))
    ]

    bundle = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "generated_at": now,
        "version": version,
        "patch": patch,
        "previous_patch": previous_patch_name,
        "blended_with_previous": blended,
        "champions": champions,
        "tier_lanes": ordered_tiers,
        "details": ordered_details,
    }

    args.out_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = args.out_dir / "bundle.json.gz"
    raw_json = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(bundle_path, "wb", compresslevel=9) as gz:
        gz.write(raw_json)

    gz_bytes = bundle_path.read_bytes()
    sha256_hex = hashlib.sha256(gz_bytes).hexdigest()

    meta = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "generated_at": now,
        "version": version,
        "patch": patch,
        "previous_patch": previous_patch_name,
        "blended_with_previous": blended,
        "champions_count": len(champions),
        "details_count": len(ordered_details),
        "sha256": sha256_hex,
        "size_bytes": len(gz_bytes),
    }
    meta_path = args.out_dir / "meta.json"
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    flags_path = args.out_dir / "sync_flags.json"
    flags_path.write_text(
        json.dumps(
            {
                "patch_changed": patch_changed,
                "old_patch": prev_latest.get("patch") if prev_latest else None,
                "new_patch": patch,
                "snapshot_id": snapshot_id,
            }
        ),
        encoding="utf-8",
    )

    print(
        f"[done] snapshot={snapshot_id} · bundle={len(gz_bytes)/1024/1024:.2f} MB "
        f"(raw {len(raw_json)/1024/1024:.2f} MB) · details={len(ordered_details)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
