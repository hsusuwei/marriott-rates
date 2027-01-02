"""
平行抓取 USTATZ 上全台灣所有萬豪體系 (Marriott Bonvoy) 飯店（共 26 家）
並與日本萬豪快取整合儲存至 marriott_japan_cache.json
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import html as html_lib
import json
from pathlib import Path
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

TAIWAN_INDEX_URL = "https://www.ustatz.com/hotelGroups/Taiwan"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

RECORD_PATTERN = re.compile(
    r'eachObj=\{\s*hotelname:\s*"([^"]*)",\s*checkin:\s*"([^"]*)",\s*'
    r'awardPoints:\s*"([^"]*)",\s*currency:\s*"([^"]*)",\s*'
    r'cash:\s*"([^"]*)",\s*bookingUrl:\s*"([^"]*)"',
    re.DOTALL,
)


def compute_retry_delay(err: Exception, attempt: int, base_wait: float) -> float:
    if isinstance(err, urllib.error.HTTPError) and err.code == 429:
        retry_after = err.headers.get("Retry-After") if err.headers else None
        if retry_after:
            try:
                return min(max(float(retry_after), 20.0), 90.0) + random.uniform(1.0, 3.0)
            except ValueError:
                pass
        return min(25.0 * (attempt + 1), 90.0) + random.uniform(1.0, 3.0)
    return base_wait * (attempt + 1) + random.uniform(0.5, 1.5)


def get_taiwan_marriott_list(old_tw_cache: dict | None = None) -> list[dict]:
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(TAIWAN_INDEX_URL, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                page_html = resp.read().decode("utf-8", errors="ignore")

            links = re.findall(
                r"/hotelGroups/Taiwan/marriott\?hotelcode=([^&\"']+)&(?:amp;)?hotelname=([^\"'>]+)",
                page_html,
            )
            unique = {}
            for code, raw_name in links:
                code = code.strip()
                name = html_lib.unescape(raw_name).strip()
                if code == "TPESC" and name == "Suz":
                    name = "Suz & Catorze Taipei, a Tribute Portfolio Hotel"
                if code not in unique or len(name) > len(unique[code]):
                    unique[code] = name

            if unique:
                return [
                    {"code": c, "name": n}
                    for c, n in sorted(unique.items(), key=lambda x: x[1])
                ]
            raise ValueError("Taiwan index page returned 0 hotel links")
        except Exception as e:
            last_err = e
            if attempt < 4:
                wait_s = compute_retry_delay(e, attempt, 3.0)
                print(f"⚠️ 取得台灣飯店列表失敗 ({e})，等待 {wait_s:.1f}s 後重試 ({attempt + 1}/4)...")
                time.sleep(wait_s)

    if old_tw_cache:
        fallback = [
            {"code": k, "name": v["name"]}
            for k, v in old_tw_cache.items()
            if v.get("name")
        ]
        if fallback:
            fallback.sort(key=lambda x: x["name"])
            print(f"⚠️ 台灣列表頁持續失敗 ({last_err})，改沿用舊快取中的 {len(fallback)} 家台灣飯店名單繼續更新。")
            return fallback

    raise RuntimeError(f"無法取得台灣飯店列表且無舊快取可用：{last_err}")


def fetch_single_hotel(
    hotel: dict,
    max_attempts: int = 5,
    timeout: int = 30,
    backoff_base: float = 2.0,
) -> tuple[str, dict]:
    code = hotel["code"]
    name = hotel["name"]
    url = (
        "https://www.ustatz.com/hotelGroups/Taiwan/marriott?"
        + urllib.parse.urlencode({"hotelcode": code, "hotelname": name})
    )
    for attempt in range(max_attempts):
        time.sleep(random.uniform(2.5, 4.0))
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html_text = resp.read().decode("utf-8", errors="ignore")

            if "eachObj" not in html_text:
                raise ValueError("Invalid or incomplete HTML response (missing eachObj)")

            days = {}
            currency = "TWD"
            for m in RECORD_PATTERN.finditer(html_text):
                _, checkin, pts_str, curr, cash_str, _ = m.groups()
                currency = curr or "TWD"
                c_val = int(round(float(cash_str))) if float(cash_str) > 0 else -1
                p_val = int(round(float(pts_str))) if float(pts_str) > 0 else -1
                days[checkin] = [c_val, p_val]

            return code, {
                "code": code,
                "name": name,
                "country": "TW",
                "currency": currency,
                "days": days,
            }
        except Exception as e:
            if attempt == max_attempts - 1:
                return code, {
                    "code": code,
                    "name": name,
                    "country": "TW",
                    "currency": "TWD",
                    "days": {},
                    "error": str(e),
                }
            time.sleep(compute_retry_delay(e, attempt, backoff_base))
    return code, {"code": code, "name": name, "country": "TW", "currency": "TWD", "days": {}}


def main() -> None:
    t0 = time.time()
    base_dir = Path(__file__).resolve().parent
    tw_cache_path = base_dir / "marriott_taiwan_cache.json"
    jp_cache_path = base_dir / "marriott_japan_cache.json"

    old_tw_cache: dict = {}
    if tw_cache_path.exists():
        try:
            old_tw_cache = json.loads(tw_cache_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"⚠️ 讀取台灣舊快取失敗，將重新建立：{e}")

    tw_hotels = get_taiwan_marriott_list(old_tw_cache)
    print(f"📋 共找到 {len(tw_hotels)} 家台灣萬豪集團飯店，開始防限流單線程慢速抓取 (workers=1, 間隔 2.5~4.0s)...")

    tw_data = {}
    done_count = 0
    with ThreadPoolExecutor(max_workers=1) as executor:
        futures = {executor.submit(fetch_single_hotel, h, 3, 30, 3.0): h for h in tw_hotels}
        for fut in as_completed(futures):
            code, data = fut.result()
            tw_data[code] = data
            done_count += 1
            if done_count % 10 == 0 or done_count == len(tw_hotels):
                err_so_far = sum(1 for v in tw_data.values() if "error" in v)
                print(
                    f"  ⏳ 台灣萬豪進度: {done_count}/{len(tw_hotels)} ({time.time() - t0:.1f}s, 暫時失敗: {err_so_far})"
                )

    failed_hotels = [h for h in tw_hotels if "error" in tw_data.get(h["code"], {})]
    recovered_count = 0
    if failed_hotels:
        print(f"🔄 第一輪有 {len(failed_hotels)} 家台灣飯店失敗/限流，冷卻 30 秒後啟動單線程慢速補抓 (workers=1)...")
        time.sleep(30.0)
        with ThreadPoolExecutor(max_workers=1) as executor:
            futures = {
                executor.submit(fetch_single_hotel, h, 3, 40, 5.0): h
                for h in failed_hotels
            }
            for fut in as_completed(futures):
                code, data = fut.result()
                if "error" not in data:
                    tw_data[code] = data
                    recovered_count += 1

    fallback_count = 0
    final_failed: list[tuple[str, str, str]] = []
    for code, data in list(tw_data.items()):
        if "error" in data:
            err_msg = data["error"]
            prev = old_tw_cache.get(code)
            if prev and prev.get("days"):
                tw_data[code] = prev
                fallback_count += 1
                print(f"  ⚠️ [{code}] {data['name']} 補抓仍失敗 ({err_msg})，已保留舊快取有效房價。")
            else:
                final_failed.append((code, data["name"], err_msg))
                print(f"  ❌ [{code}] {data['name']} 抓取失敗且無舊快取可用：{err_msg}")

    tw_cache_path.write_text(json.dumps(tw_data, ensure_ascii=False), encoding="utf-8")

    # 合併至 marriott_japan_cache.json 讓全系統同時擁有日本 109 家 + 台灣 26 家 (共 135 家)
    merged_data = {}
    if jp_cache_path.exists():
        merged_data = json.loads(jp_cache_path.read_text(encoding="utf-8"))
        for k, v in merged_data.items():
            if "country" not in v:
                v["country"] = "JP"
            if "currency" not in v:
                v["currency"] = "JPY"

    merged_data.update(tw_data)
    jp_cache_path.write_text(json.dumps(merged_data, ensure_ascii=False), encoding="utf-8")
    ok_tw = len(tw_hotels) - len(final_failed) - fallback_count
    print(
        f"✅ 台灣萬豪抓取完成！耗時 {time.time() - t0:.1f} 秒｜成功更新: {ok_tw}/{len(tw_hotels)} 家"
        f"（含第二輪補抓成功 {recovered_count} 家、舊快取保護 {fallback_count} 家、無資料 {len(final_failed)} 家）"
    )
    print(f"✅ 目前已合併收錄共 {len(merged_data)} 家萬豪飯店。")


if __name__ == "__main__":
    main()
