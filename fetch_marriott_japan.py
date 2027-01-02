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

INDEX_URL = "https://www.ustatz.com/hotelGroups/Japan"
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


def get_marriott_hotel_list(old_cache: dict | None = None) -> list[dict]:
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(INDEX_URL, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                page_html = resp.read().decode("utf-8", errors="ignore")

            links = re.findall(
                r"/hotelGroups/Japan/marriott\?hotelcode=([^&\"']+)&(?:amp;)?hotelname=([^\"'>]+)",
                page_html,
            )
            unique = {}
            for code, raw_name in links:
                unique[code] = html_lib.unescape(raw_name).strip()

            if unique:
                return [
                    {"code": c, "name": n}
                    for c, n in sorted(unique.items(), key=lambda x: x[1])
                ]
            raise ValueError("Japan index page returned 0 hotel links")
        except Exception as e:
            last_err = e
            if attempt < 4:
                wait_s = compute_retry_delay(e, attempt, 3.0)
                print(f"⚠️ 取得日本飯店列表失敗 ({e})，等待 {wait_s:.1f}s 後重試 ({attempt + 1}/4)...")
                time.sleep(wait_s)

    if old_cache:
        fallback = [
            {"code": k, "name": v["name"]}
            for k, v in old_cache.items()
            if v.get("country", "JP") == "JP" and v.get("name")
        ]
        if fallback:
            fallback.sort(key=lambda x: x["name"])
            print(f"⚠️ 列表頁持續失敗 ({last_err})，改沿用舊快取中的 {len(fallback)} 家日本飯店名單繼續更新。")
            return fallback

    raise RuntimeError(f"無法取得日本飯店列表且無舊快取可用：{last_err}")


def fetch_single_hotel(
    hotel: dict,
    max_attempts: int = 5,
    timeout: int = 30,
    backoff_base: float = 2.0,
) -> tuple[str, dict]:
    code = hotel["code"]
    name = hotel["name"]
    url = (
        "https://www.ustatz.com/hotelGroups/Japan/marriott?"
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
            currency = "JPY"
            for m in RECORD_PATTERN.finditer(html_text):
                _, checkin, pts_str, curr, cash_str, _ = m.groups()
                currency = curr or "JPY"
                c_val = int(round(float(cash_str))) if float(cash_str) > 0 else -1
                p_val = int(round(float(pts_str))) if float(pts_str) > 0 else -1
                days[checkin] = [c_val, p_val]

            return code, {
                "code": code,
                "name": name,
                "country": "JP",
                "currency": currency,
                "days": days,
            }
        except Exception as e:
            if attempt == max_attempts - 1:
                return code, {
                    "code": code,
                    "name": name,
                    "country": "JP",
                    "currency": "JPY",
                    "days": {},
                    "error": str(e),
                }
            time.sleep(compute_retry_delay(e, attempt, backoff_base))
    return code, {"code": code, "name": name, "country": "JP", "currency": "JPY", "days": {}}


def main() -> None:
    t0 = time.time()
    cache_path = Path(__file__).resolve().parent / "marriott_japan_cache.json"
    old_cache: dict = {}
    if cache_path.exists():
        try:
            old_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"⚠️ 讀取舊快取失敗，將重新建立：{e}")

    hotels = get_marriott_hotel_list(old_cache)
    print(f"📋 共找到 {len(hotels)} 家日本萬豪集團飯店，開始防限流單線程慢速抓取 (workers=1, 間隔 2.5~4.0s)...")

    all_data = {}
    done_count = 0
    with ThreadPoolExecutor(max_workers=1) as executor:
        futures = {executor.submit(fetch_single_hotel, h, 3, 30, 3.0): h for h in hotels}
        for fut in as_completed(futures):
            code, data = fut.result()
            all_data[code] = data
            done_count += 1
            if done_count % 20 == 0 or done_count == len(hotels):
                err_so_far = sum(1 for v in all_data.values() if "error" in v)
                print(
                    f"  ⏳ 進度: {done_count}/{len(hotels)} ({time.time() - t0:.1f}s, 暫時失敗: {err_so_far})"
                )

    failed_hotels = [h for h in hotels if "error" in all_data.get(h["code"], {})]
    recovered_count = 0
    if failed_hotels:
        print(f"🔄 第一輪有 {len(failed_hotels)} 家日本飯店失敗/限流，冷卻 30 秒後啟動單線程慢速補抓 (workers=1)...")
        time.sleep(30.0)
        with ThreadPoolExecutor(max_workers=1) as executor:
            futures = {
                executor.submit(fetch_single_hotel, h, 3, 40, 5.0): h
                for h in failed_hotels
            }
            for fut in as_completed(futures):
                code, data = fut.result()
                if "error" not in data:
                    all_data[code] = data
                    recovered_count += 1

    fallback_count = 0
    final_failed: list[tuple[str, str, str]] = []
    for code, data in list(all_data.items()):
        if "error" in data:
            err_msg = data["error"]
            prev = old_cache.get(code)
            if prev and prev.get("days"):
                all_data[code] = prev
                fallback_count += 1
                print(f"  ⚠️ [{code}] {data['name']} 補抓仍失敗 ({err_msg})，已保留舊快取有效房價。")
            else:
                final_failed.append((code, data["name"], err_msg))
                print(f"  ❌ [{code}] {data['name']} 抓取失敗且無舊快取可用：{err_msg}")

    # 保留既有快取中的台灣飯店資料（避免單獨執行本檔時洗掉台灣資料）
    for k, v in old_cache.items():
        if k not in all_data and v.get("country") == "TW":
            all_data[k] = v

    cache_path.write_text(
        json.dumps(all_data, ensure_ascii=False), encoding="utf-8"
    )
    ok_jp = len(hotels) - len(final_failed) - fallback_count
    print(
        f"✅ 日本萬豪抓取完成！耗時 {time.time() - t0:.1f} 秒｜成功更新: {ok_jp}/{len(hotels)} 家"
        f"（含第二輪補抓成功 {recovered_count} 家、舊快取保護 {fallback_count} 家、無資料 {len(final_failed)} 家）"
        f"｜快取大小: {cache_path.stat().st_size / 1024:.1f} KB"
    )


if __name__ == "__main__":
    main()
