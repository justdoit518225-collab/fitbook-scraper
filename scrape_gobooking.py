# -*- coding: utf-8 -*-
"""
goBooking（Pick Pick 等）球場預約時段記錄爬蟲。

功能：
- 呼叫 goBooking 公開 API `get_room_bookingtime?QRID=...` 取得目前與未來的已預約時段（無需登入）。
- 與 Google 試算表指定分頁（預設「PickPick訂場紀錄」）既有資料合併：
  - 新增的未來預約：狀態設為「已預約」，記錄首次記錄時間與最後確認時間。
  - 時間已過（結束時間 <= 現在）的既有預約：永久保留不刪除，狀態自動轉為「已結束」。
  - 尚未開始（開始時間 > 現在）卻從 API 消失的既有預約：狀態轉為「已取消」。
  - 進行中（開始時間 <= 現在 < 結束時間）：維持「已預約」，避免誤判取消。
- 僅在有新增或狀態/項目異動時才寫入試算表，節省 API 配額。
- 可獨立執行（`python scrape_gobooking.py`），亦可由 `scrape_fitbook.py` 自動呼叫。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

GOBOOKING_SHEET_DEFAULT = "PickPick訂場紀錄"
GOBOOKING_COLUMNS = [
    "場地",
    "日期",
    "星期",
    "開始時間",
    "結束時間",
    "時數",
    "預約項目",
    "狀態",
    "首次記錄時間",
    "最後確認時間",
]
WEEKDAY_ZH = ["一", "二", "三", "四", "五", "六", "日"]


def _tz_from_cfg(cfg: dict[str, Any]) -> ZoneInfo:
    name = (cfg.get("timezone") or "Asia/Taipei").strip() or "Asia/Taipei"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Taipei")


def _norm_date(date_str: str) -> str:
    s = str(date_str or "").strip().replace("-", "/")
    parts = s.split("/")
    if len(parts) == 3:
        try:
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            return f"{y:04d}/{m:02d}/{d:02d}"
        except ValueError:
            pass
    return s


def _norm_time(time_str: str, *, is_end: bool = False) -> str:
    s = str(time_str or "").strip()
    if is_end and s == "00:00":
        return "24:00"
    parts = s.split(":")
    if len(parts) >= 2:
        try:
            h, m = int(parts[0]), int(parts[1])
            if is_end and h == 0 and m == 0:
                return "24:00"
            return f"{h:02d}:{m:02d}"
        except ValueError:
            pass
    return s


def _parse_slot_datetimes(
    date_str: str, start_str: str, end_str: str, tz: ZoneInfo
) -> tuple[datetime | None, datetime | None, str, float | None]:
    """回傳 (start_dt, end_dt, weekday_zh, hours)。"""
    d_norm = _norm_date(date_str)
    try:
        base_date = datetime.strptime(d_norm, "%Y/%m/%d")
    except ValueError:
        return None, None, "", None

    weekday = WEEKDAY_ZH[base_date.weekday()]

    def _hm_to_minutes(t: str) -> int | None:
        parts = t.split(":")
        if len(parts) < 2:
            return None
        try:
            return int(parts[0]) * 60 + int(parts[1])
        except ValueError:
            return None

    sm = _hm_to_minutes(start_str)
    em = _hm_to_minutes(end_str)
    if sm is None or em is None:
        return None, None, weekday, None

    if em <= sm:
        em += 24 * 60

    start_dt = (base_date + timedelta(minutes=sm)).replace(tzinfo=tz)
    end_dt = (base_date + timedelta(minutes=em)).replace(tzinfo=tz)
    hours = round((em - sm) / 60.0, 2)
    return start_dt, end_dt, weekday, hours


def _format_hours(hours: float | None) -> str | int | float:
    if hours is None:
        return ""
    if float(hours).is_integer():
        return int(hours)
    return hours


def fetch_gobooking_room(
    owner: str,
    qrid: str,
    *,
    session: requests.Session | None = None,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    """呼叫 goBooking 公開 API 取得場地已預約時段清單。"""
    owner = owner.strip().strip("/")
    qrid = str(qrid).strip()
    url = f"https://gobooking.tw/{owner}/get_room_bookingtime"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": f"https://gobooking.tw/{owner}/room.html?{qrid}",
        "Accept": "application/json, text/plain, */*",
    }
    sess = session or requests.Session()
    resp = sess.get(url, params={"QRID": qrid}, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _format_gobooking_sheet(sh: Any, ws: Any, num_rows: int) -> None:
    """套用與其他分頁一致的標題樣式、凍結首列與欄寬。"""
    sheet_id = ws.id
    num_cols = len(GOBOOKING_COLUMNS)
    widths = [170, 105, 55, 85, 85, 65, 280, 85, 160, 160]
    reqs: list[dict[str, Any]] = [
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"frozenRowCount": 1},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": num_cols,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {
                            "red": 0.851,
                            "green": 0.882,
                            "blue": 0.949,
                        },
                        "textFormat": {
                            "fontFamily": "Microsoft JhengHei",
                            "fontSize": 10,
                            "bold": True,
                        },
                        "horizontalAlignment": "CENTER",
                        "verticalAlignment": "MIDDLE",
                    }
                },
                "fields": (
                    "userEnteredFormat(backgroundColor,textFormat,"
                    "horizontalAlignment,verticalAlignment)"
                ),
            }
        },
    ]
    if num_rows > 1:
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": num_rows,
                        "startColumnIndex": 0,
                        "endColumnIndex": num_cols,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "textFormat": {
                                "fontFamily": "Microsoft JhengHei",
                                "fontSize": 10,
                            },
                            "verticalAlignment": "MIDDLE",
                        }
                    },
                    "fields": "userEnteredFormat(textFormat,verticalAlignment)",
                }
            }
        )
    for idx, px in enumerate(widths):
        reqs.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": idx,
                        "endIndex": idx + 1,
                    },
                    "properties": {"pixelSize": px},
                    "fields": "pixelSize",
                }
            }
        )
    sh.batch_update({"requests": reqs})


def sync_gobooking_to_sheet(
    cfg: dict[str, Any],
    sh: Any,
    *,
    http_session: requests.Session | None = None,
    now_local: datetime | None = None,
    force_write: bool = False,
) -> str:
    """同步 goBooking 預約時段至 Google 試算表，回傳摘要訊息。"""
    if not cfg.get("gobooking_enabled", False):
        return ""

    rooms = cfg.get("gobooking_rooms") or []
    if not rooms:
        return ""

    from google_sheets_export import (
        _col_a1,
        _ensure_worksheet,
        _gspread_call_with_retry,
    )

    tz = _tz_from_cfg(cfg)
    if now_local is None:
        now_local = datetime.now(tz)
    now_str = now_local.strftime("%Y-%m-%d %H:%M:%S")

    sheet_name = (cfg.get("gobooking_sheet_name") or GOBOOKING_SHEET_DEFAULT).strip()
    ws = _ensure_worksheet(sh, sheet_name, rows=2000, cols=len(GOBOOKING_COLUMNS))
    existing_values = _gspread_call_with_retry(lambda: ws.get_all_values())

    records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    is_new_sheet = not existing_values or not any(
        str(c).strip() for c in existing_values[0]
    )

    if not is_new_sheet and len(existing_values) >= 2:
        header = existing_values[0]
        for row in existing_values[1:]:
            if not any(str(c).strip() for c in row):
                continue
            rec = dict(zip(header, row))
            label = str(rec.get("場地", "")).strip()
            d_norm = _norm_date(rec.get("日期", ""))
            s_norm = _norm_time(rec.get("開始時間", ""), is_end=False)
            e_norm = _norm_time(rec.get("結束時間", ""), is_end=True)
            if not label or not d_norm or not s_norm:
                continue
            _, _, wk, hrs = _parse_slot_datetimes(d_norm, s_norm, e_norm, tz)
            key = (label, d_norm, s_norm, e_norm)
            records[key] = {
                "場地": label,
                "日期": d_norm,
                "星期": str(rec.get("星期", "")).strip() or wk,
                "開始時間": s_norm,
                "結束時間": e_norm,
                "時數": rec.get("時數", "") if str(rec.get("時數", "")).strip() else _format_hours(hrs),
                "預約項目": str(rec.get("預約項目", "")).strip(),
                "狀態": str(rec.get("狀態", "")).strip() or "已預約",
                "首次記錄時間": str(rec.get("首次記錄時間", "")).strip() or now_str,
                "最後確認時間": str(rec.get("最後確認時間", "")).strip() or now_str,
            }

    added_n = 0
    updated_n = 0
    finished_n = 0
    cancelled_n = 0
    changed = is_new_sheet or force_write
    live_keys_all: set[tuple[str, str, str, str]] = set()
    fetched_labels: set[str] = set()

    for room in rooms:
        label = str(room.get("label") or "").strip()
        owner = str(room.get("owner") or "").strip()
        qrid = str(room.get("qrid") or "").strip()
        if not label or not owner or not qrid:
            continue

        raw_items = fetch_gobooking_room(owner, qrid, session=http_session)
        fetched_labels.add(label)

        for item in raw_items:
            d_norm = _norm_date(item.get("date", ""))
            s_norm = _norm_time(item.get("start", ""), is_end=False)
            e_norm = _norm_time(item.get("end", ""), is_end=True)
            name = str(item.get("name") or "").strip()
            if not d_norm or not s_norm:
                continue

            _, _, wk, hrs = _parse_slot_datetimes(d_norm, s_norm, e_norm, tz)
            key = (label, d_norm, s_norm, e_norm)
            live_keys_all.add(key)

            if key not in records:
                records[key] = {
                    "場地": label,
                    "日期": d_norm,
                    "星期": wk,
                    "開始時間": s_norm,
                    "結束時間": e_norm,
                    "時數": _format_hours(hrs),
                    "預約項目": name,
                    "狀態": "已預約",
                    "首次記錄時間": now_str,
                    "最後確認時間": now_str,
                }
                added_n += 1
                changed = True
            else:
                rec = records[key]
                if rec["預約項目"] != name or rec["狀態"] != "已預約":
                    rec["預約項目"] = name
                    rec["狀態"] = "已預約"
                    rec["最後確認時間"] = now_str
                    updated_n += 1
                    changed = True

    # 檢查既有紀錄中不在本次 API 回傳內的項目（已結束或已取消）
    for key, rec in records.items():
        label, d_norm, s_norm, e_norm = key
        if label not in fetched_labels:
            continue
        if key in live_keys_all:
            continue
        if rec["狀態"] != "已預約":
            continue

        start_dt, end_dt, _, _ = _parse_slot_datetimes(d_norm, s_norm, e_norm, tz)
        if end_dt is not None and end_dt <= now_local:
            rec["狀態"] = "已結束"
            finished_n += 1
            changed = True
        elif start_dt is not None and start_dt <= now_local:
            # 進行中的場次，維持「已預約」避免誤判取消
            continue
        elif start_dt is not None and start_dt > now_local:
            rec["狀態"] = "已取消"
            rec["最後確認時間"] = now_str
            cancelled_n += 1
            changed = True

    if not changed:
        return f"goBooking 無異動（共 {len(records)} 筆）"

    # 有異動寫入時，順便更新所有目前仍為 live 的最後確認時間
    for key in live_keys_all:
        if key in records:
            records[key]["最後確認時間"] = now_str

    # 排序：日期由新到舊、開始時間由晚到早、場地名稱排序
    sorted_recs = sorted(
        records.values(),
        key=lambda r: (r["日期"], r["開始時間"], r["場地"]),
        reverse=True,
    )

    out_rows: list[list[Any]] = [list(GOBOOKING_COLUMNS)]
    for r in sorted_recs:
        out_rows.append([r.get(col, "") for col in GOBOOKING_COLUMNS])

    needed_rows = max(len(out_rows) + 20, 200)
    if ws.row_count < needed_rows:
        _gspread_call_with_retry(
            lambda: ws.resize(rows=needed_rows, cols=len(GOBOOKING_COLUMNS))
        )

    _gspread_call_with_retry(lambda: ws.clear())
    end_a1 = f"{_col_a1(len(GOBOOKING_COLUMNS))}{len(out_rows)}"
    _gspread_call_with_retry(
        lambda: ws.update(
            values=out_rows,
            range_name=f"A1:{end_a1}",
            value_input_option="USER_ENTERED",
        )
    )
    _gspread_call_with_retry(lambda: _format_gobooking_sheet(sh, ws, len(out_rows)))

    parts: list[str] = []
    if added_n:
        parts.append(f"新增 {added_n}")
    if updated_n:
        parts.append(f"更新 {updated_n}")
    if finished_n:
        parts.append(f"已結束 {finished_n}")
    if cancelled_n:
        parts.append(f"已取消 {cancelled_n}")
    detail = "、".join(parts) if parts else "強制同步"
    return f"goBooking 寫入「{sheet_name}」（{detail}，總計 {len(sorted_recs)} 筆）"


def main() -> None:
    parser = argparse.ArgumentParser(description="goBooking 球場預約時段記錄")
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使無異動也強制重寫試算表與格式",
    )
    args = parser.parse_args()

    from google_sheets_export import google_sheets_enabled, open_spreadsheet
    from scrape_fitbook import load_config

    cfg = load_config()
    if not google_sheets_enabled(cfg):
        print("未設定 Google 試算表或服務帳戶金鑰，略過。")
        return

    sh = open_spreadsheet(cfg)
    msg = sync_gobooking_to_sheet(cfg, sh, force_write=args.force)
    print(msg or "goBooking 未啟用或無設定場地。")


if __name__ == "__main__":
    main()
