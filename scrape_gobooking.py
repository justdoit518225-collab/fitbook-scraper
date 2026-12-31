# -*- coding: utf-8 -*-
"""
goBooking（Pick Pick 等）球場預約時段記錄爬蟲。

功能：
- 呼叫 goBooking 公開 API `get_room_bookingtime?QRID=...` 取得目前與未來的已預約時段（無需登入）。
- 呼叫 goBooking `holiday_list.json` 取得國定假日清單，精準判定「平日／假日」費率。
- 依場地價目表（場地預約 / 季繳方案）自動計算每筆「預估金額」與「當日總進帳」。
- 與 Google 試算表指定分頁（預設「PickPick訂場紀錄」）既有資料合併：
  - 新增的未來預約：狀態設為「已預約」，記錄首次記錄時間與最後確認時間。
  - 時間已過（結束時間 <= 現在）的既有預約：永久保留不刪除，狀態自動轉為「已結束」。
  - 尚未開始（開始時間 > 現在）卻從 API 消失的既有預約：狀態轉為「已取消」（預估金額歸 0）。
  - 進行中（開始時間 <= 現在 < 結束時間）：維持「已預約」，避免誤判取消。
- 排序：時間近的擺最上面（日期由早到晚、開始時間由早到晚）。
- 僅在有新增或狀態/項目異動時才寫入試算表，節省 API 配額。
- 可獨立執行（`python scrape_gobooking.py`），亦可由 `scrape_fitbook.py` 自動呼叫。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

GOBOOKING_SHEET_DEFAULT = "PickPick訂場紀錄"
GOBOOKING_PIVOT_SHEET_DEFAULT = "PickPick每日樞紐"
GOBOOKING_COLUMNS = [
    "場地",
    "日期",
    "月份",
    "週別",
    "星期",
    "平假日",
    "開始時間",
    "結束時間",
    "時數",
    "預約項目",
    "預估金額",
    "當日總進帳",
    "狀態",
    "首次記錄時間",
    "最後確認時間",
]
WEEKDAY_ZH = ["一", "二", "三", "四", "五", "六", "日"]

# 價目表（單位：元 / 小時），每條為 (起始分鐘, 結束分鐘, 每小時費率)
# 場地預約（國定假日以假日費率計價）
RATES_STANDARD_WEEKDAY = [
    (0, 8 * 60, 500),       # 00:00 - 02:00 / 06:00 - 08:00: $500/hr
    (8 * 60, 18 * 60, 880), # 08:00 - 18:00: $880/hr
    (18 * 60, 24 * 60, 1190),  # 18:00 - 24:00: $1,190/hr
]
RATES_STANDARD_HOLIDAY = [
    (0, 6 * 60, 880),        # 00:00 - 06:00: $880/hr
    (6 * 60, 8 * 60, 700),   # 06:00 - 08:00: $700/hr
    (8 * 60, 24 * 60, 1190), # 08:00 - 24:00: $1,190/hr
]
# 季繳方案-限工作人員操作
RATES_SEASON_WEEKDAY = [
    (0, 18 * 60, 880),       # 06:00 - 18:00: $880/hr
    (18 * 60, 24 * 60, 1190),  # 18:00 - 24:00: $1,190/hr
]
RATES_SEASON_HOLIDAY = [
    (0, 24 * 60, 1190),      # 06:00 - 24:00: $1,190/hr
]
# 發球機-自主練習區
RATES_BALLMACHINE_WEEKDAY = [
    (0, 18 * 60, 350),       # 00:00 - 02:00 / 06:00 - 18:00: $350/hr
    (18 * 60, 24 * 60, 450), # 18:00 - 24:00: $450/hr
]
RATES_BALLMACHINE_WEEKEND = [
    (0, 6 * 60, 350),        # 00:00 - 02:00: $350/hr
    (6 * 60, 24 * 60, 450),  # 06:00 - 24:00: $450/hr
]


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


def _hm_to_minutes(t: str) -> int | None:
    parts = t.split(":")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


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


def _month_and_week_labels(date_str: str) -> tuple[str, str]:
    """依日期回傳 (月份 YYYY/MM, 週別 YYYY/MM/DD~MM/DD 週一至週日)。"""
    d_norm = _norm_date(date_str)
    try:
        dt = datetime.strptime(d_norm, "%Y/%m/%d")
    except ValueError:
        return "", ""
    month_label = dt.strftime("%Y/%m")
    monday = dt - timedelta(days=dt.weekday())
    sunday = monday + timedelta(days=6)
    week_label = f"{monday.strftime('%Y/%m/%d')}~{sunday.strftime('%m/%d')}"
    return month_label, week_label


def fetch_gobooking_holidays(
    owner: str,
    *,
    session: requests.Session | None = None,
    timeout: int = 15,
) -> set[str]:
    """取得 goBooking 國定假日清單（YYYY/MM/DD）。"""
    owner = owner.strip().strip("/")
    url = f"https://gobooking.tw/{owner}/holiday_list.json"
    headers = {"User-Agent": "Mozilla/5.0"}
    sess = session or requests.Session()
    try:
        resp = sess.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return set()
        return {
            _norm_date(item.get("date", ""))
            for item in data
            if isinstance(item, dict) and item.get("date")
        }
    except Exception:
        return set()


def _is_weekend_only(date_str: str) -> bool:
    d_norm = _norm_date(date_str)
    try:
        dt = datetime.strptime(d_norm, "%Y/%m/%d")
        return dt.weekday() >= 5  # 週六(5)、週日(6)
    except ValueError:
        return False


def _is_holiday(date_str: str, holidays: set[str]) -> bool:
    d_norm = _norm_date(date_str)
    if d_norm in holidays:
        return True
    return _is_weekend_only(d_norm)


def calculate_slot_price(
    date_str: str,
    start_str: str,
    end_str: str,
    booking_name: str,
    status: str,
    holidays: set[str],
    room_label: str = "",
) -> tuple[str, int]:
    """回傳 (平假日標籤, 預估金額)。若狀態為已取消則金額為 0。"""
    is_hol = _is_holiday(date_str, holidays)
    day_type = "假日" if is_hol else "平日"
    if status == "已取消":
        return day_type, 0

    sm = _hm_to_minutes(start_str)
    em = _hm_to_minutes(end_str)
    if sm is None or em is None:
        return day_type, 0
    if em <= sm:
        em += 24 * 60

    is_ballmachine = "發球機" in (room_label or "") or "發球機" in (booking_name or "")
    is_season = (not is_ballmachine) and ("季繳" in (booking_name or ""))

    def _use_holiday_rate(d_str: str) -> bool:
        if is_ballmachine:
            # goBooking 發球機 holiday=0，僅週六日計假日費率
            return _is_weekend_only(d_str)
        return _is_holiday(d_str, holidays)

    def _rates_for(hol: bool) -> list[tuple[int, int, int]]:
        if is_ballmachine:
            return RATES_BALLMACHINE_WEEKEND if hol else RATES_BALLMACHINE_WEEKDAY
        if is_season:
            return RATES_SEASON_HOLIDAY if hol else RATES_SEASON_WEEKDAY
        return RATES_STANDARD_HOLIDAY if hol else RATES_STANDARD_WEEKDAY

    # 若跨午夜，後半段依隔天的平假日計價
    next_date_str = date_str
    try:
        next_date_str = (
            datetime.strptime(_norm_date(date_str), "%Y/%m/%d") + timedelta(days=1)
        ).strftime("%Y/%m/%d")
    except ValueError:
        pass
    is_curr_rate_hol = _use_holiday_rate(date_str)
    is_next_rate_hol = _use_holiday_rate(next_date_str)

    total = 0.0
    # 拆成當天 [sm, min(em, 1440)) 與隔天 [0, em - 1440)
    segments: list[tuple[int, int, bool]] = []
    if sm < 24 * 60:
        segments.append((sm, min(em, 24 * 60), is_curr_rate_hol))
    if em > 24 * 60:
        segments.append((0, em - 24 * 60, is_next_rate_hol))

    for seg_s, seg_e, seg_hol in segments:
        for r_start, r_end, rate in _rates_for(seg_hol):
            overlap_s = max(seg_s, r_start)
            overlap_e = min(seg_e, r_end)
            if overlap_e > overlap_s:
                total += (overlap_e - overlap_s) / 60.0 * rate

    return day_type, int(round(total))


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
    """套用與其他分頁一致的標題樣式、凍結首列、金額格式與欄寬。"""
    sheet_id = ws.id
    num_cols = len(GOBOOKING_COLUMNS)
    # 場地, 日期, 月份, 週別, 星期, 平假日, 開始時間, 結束時間, 時數, 預約項目, 預估金額, 當日總進帳, 狀態, 首次記錄時間, 最後確認時間
    widths = [165, 100, 80, 135, 50, 65, 80, 80, 55, 250, 95, 110, 80, 155, 155]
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
        # 時數(col 8 / I) 整數數字格式（避免殘留舊欄位的貨幣格式）
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": num_rows,
                        "startColumnIndex": 8,
                        "endColumnIndex": 9,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {
                                "type": "NUMBER",
                                "pattern": "0",
                            },
                            "horizontalAlignment": "RIGHT",
                        }
                    },
                    "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                }
            }
        )
        # 預約項目(col 9 / J) 純文字靠左（清除舊欄位的貨幣/粗體殘留）
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": num_rows,
                        "startColumnIndex": 9,
                        "endColumnIndex": 10,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {
                                "type": "TEXT",
                            },
                            "horizontalAlignment": "LEFT",
                        }
                    },
                    "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                }
            }
        )
        # 預估金額(col 10 / K) 與 當日總進帳(col 11 / L) 貨幣格式
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": num_rows,
                        "startColumnIndex": 10,
                        "endColumnIndex": 12,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {
                                "type": "CURRENCY",
                                "pattern": "$#,##0",
                            },
                            "horizontalAlignment": "RIGHT",
                        }
                    },
                    "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                }
            }
        )
        # 當日總進帳(col 11 / L) 加粗方便閱讀
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": num_rows,
                        "startColumnIndex": 11,
                        "endColumnIndex": 12,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "textFormat": {
                                "fontFamily": "Microsoft JhengHei",
                                "fontSize": 10,
                                "bold": True,
                            },
                        }
                    },
                    "fields": "userEnteredFormat.textFormat",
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

    # 載入國定假日清單
    first_owner = str(rooms[0].get("owner") or "pickpick").strip()
    holidays = fetch_gobooking_holidays(first_owner, session=http_session)

    sheet_name = (cfg.get("gobooking_sheet_name") or GOBOOKING_SHEET_DEFAULT).strip()
    ws = _ensure_worksheet(sh, sheet_name, rows=2000, cols=len(GOBOOKING_COLUMNS))
    existing_values = _gspread_call_with_retry(lambda: ws.get_all_values())

    records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    is_new_sheet = not existing_values or not any(
        str(c).strip() for c in existing_values[0]
    )
    schema_changed = (
        not is_new_sheet
        and existing_values[0][: len(GOBOOKING_COLUMNS)] != GOBOOKING_COLUMNS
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
            bname = str(rec.get("預約項目", "")).strip()
            status = str(rec.get("狀態", "")).strip() or "已預約"
            day_type, price = calculate_slot_price(
                d_norm, s_norm, e_norm, bname, status, holidays, room_label=label
            )
            key = (label, d_norm, s_norm, e_norm)
            records[key] = {
                "場地": label,
                "日期": d_norm,
                "星期": str(rec.get("星期", "")).strip() or wk,
                "平假日": day_type,
                "開始時間": s_norm,
                "結束時間": e_norm,
                "時數": _format_hours(hrs),
                "預約項目": bname,
                "預估金額": price,
                "狀態": status,
                "首次記錄時間": str(rec.get("首次記錄時間", "")).strip() or now_str,
                "最後確認時間": str(rec.get("最後確認時間", "")).strip() or now_str,
            }

    added_n = 0
    updated_n = 0
    finished_n = 0
    cancelled_n = 0
    changed = is_new_sheet or schema_changed or force_write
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
            day_type, price = calculate_slot_price(
                d_norm, s_norm, e_norm, name, "已預約", holidays, room_label=label
            )
            key = (label, d_norm, s_norm, e_norm)
            live_keys_all.add(key)

            if key not in records:
                records[key] = {
                    "場地": label,
                    "日期": d_norm,
                    "星期": wk,
                    "平假日": day_type,
                    "開始時間": s_norm,
                    "結束時間": e_norm,
                    "時數": _format_hours(hrs),
                    "預約項目": name,
                    "預估金額": price,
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
                    rec["平假日"] = day_type
                    rec["預估金額"] = price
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
            rec["預估金額"] = 0
            rec["最後確認時間"] = now_str
            cancelled_n += 1
            changed = True

    if not changed:
        return f"goBooking 無異動（共 {len(records)} 筆）"

    # 有異動寫入時，順便更新所有目前仍為 live 的最後確認時間
    for key in live_keys_all:
        if key in records:
            records[key]["最後確認時間"] = now_str

    # 排序：時間近的擺最上面（日期由早到晚、開始時間由早到晚、場地名稱排序）
    sorted_recs = sorted(
        records.values(),
        key=lambda r: (r["日期"], r["開始時間"], r["場地"]),
    )

    out_rows: list[list[Any]] = [list(GOBOOKING_COLUMNS)]
    for idx, r in enumerate(sorted_recs, start=2):
        month_label, week_label = _month_and_week_labels(r.get("日期", ""))
        # 當日總進帳：在每個日期的第一列以 SUMIFS 動態加總該日預估金額（K欄；已取消之金額為 0）
        daily_formula = f'=IF(B{idx}=B{idx - 1},"",SUMIFS($K$2:$K,$B$2:$B,B{idx}))'
        out_rows.append(
            [
                r.get("場地", ""),
                r.get("日期", ""),
                month_label,
                week_label,
                r.get("星期", ""),
                r.get("平假日", ""),
                r.get("開始時間", ""),
                r.get("結束時間", ""),
                r.get("時數", ""),
                r.get("預約項目", ""),
                r.get("預估金額", 0),
                daily_formula,
                r.get("狀態", ""),
                r.get("首次記錄時間", ""),
                r.get("最後確認時間", ""),
            ]
        )

    needed_rows = max(len(out_rows) + 20, 200)
    if ws.row_count < needed_rows or ws.col_count < len(GOBOOKING_COLUMNS):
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
    ensure_gobooking_pivot_sheet(cfg, sh, ws, force=False)

    parts: list[str] = []
    if added_n:
        parts.append(f"新增 {added_n}")
    if updated_n:
        parts.append(f"更新 {updated_n}")
    if finished_n:
        parts.append(f"已結束 {finished_n}")
    if cancelled_n:
        parts.append(f"已取消 {cancelled_n}")
    detail = "、".join(parts) if parts else "格式/欄位更新"
    return f"goBooking 寫入「{sheet_name}」（{detail}，總計 {len(sorted_recs)} 筆）"


def ensure_gobooking_pivot_sheet(
    cfg: dict[str, Any],
    sh: Any,
    source_ws: Any,
    *,
    force: bool = False,
) -> str:
    """確保第 5 個工作表存在可切換「日 / 週 / 月」維度的營運樞紐總表。"""
    from google_sheets_export import _ensure_worksheet, _gspread_call_with_retry

    pivot_name = (
        cfg.get("gobooking_pivot_sheet_name") or GOBOOKING_PIVOT_SHEET_DEFAULT
    ).strip()
    pws = _ensure_worksheet(sh, pivot_name, rows=1000, cols=10)

    if not force:
        existing = _gspread_call_with_retry(lambda: pws.get_all_values())
        if (
            existing
            and len(existing[0]) >= 2
            and str(existing[0][0]).strip() == "檢視維度"
        ):
            return f"樞紐分頁「{pivot_name}」已存在"

    pivot_sheet_id = pws.id
    src = f"'{source_ws.title}'"

    # 先清除舊的樞紐分析表與儲存格內容/格式
    _gspread_call_with_retry(
        lambda: sh.batch_update(
            {
                "requests": [
                    {
                        "updateCells": {
                            "range": {
                                "sheetId": pivot_sheet_id,
                                "startRowIndex": 0,
                                "endRowIndex": pws.row_count,
                                "startColumnIndex": 0,
                                "endColumnIndex": pws.col_count,
                            },
                            "fields": "userEnteredValue,userEnteredFormat,pivotTable,dataValidation",
                        }
                    }
                ]
            }
        )
    )

    def _dim_sumifs(sum_col: str, room_name: str) -> str:
        return (
            f'=IF($B$1="月",'
            f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,SUMIFS({src}!${sum_col}$2:${sum_col},{src}!$C$2:$C,k,{src}!$A$2:$A,"{room_name}",{src}!$M$2:$M,"<>已取消"))),'
            f'IF($B$1="週",'
            f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,SUMIFS({src}!${sum_col}$2:${sum_col},{src}!$D$2:$D,k,{src}!$A$2:$A,"{room_name}",{src}!$M$2:$M,"<>已取消"))),'
            f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,SUMIFS({src}!${sum_col}$2:${sum_col},{src}!$B$2:$B,k,{src}!$A$2:$A,"{room_name}",{src}!$M$2:$M,"<>已取消")))))'
        )

    dim_keys_formula = (
        f'=IF($B$1="月",'
        f'SORT(UNIQUE(FILTER({src}!$C$2:$C,{src}!$C$2:$C<>"",{src}!$M$2:$M<>"已取消"))),'
        f'IF($B$1="週",'
        f'SORT(UNIQUE(FILTER({src}!$D$2:$D,{src}!$D$2:$D<>"",{src}!$M$2:$M<>"已取消"))),'
        f'SORT(UNIQUE(FILTER({src}!$B$2:$B,{src}!$B$2:$B<>"",{src}!$M$2:$M<>"已取消")))))'
    )
    count_formula = (
        f'=IF($B$1="月",'
        f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,COUNTIFS({src}!$C$2:$C,k,{src}!$M$2:$M,"<>已取消"))),'
        f'IF($B$1="週",'
        f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,COUNTIFS({src}!$D$2:$D,k,{src}!$M$2:$M,"<>已取消"))),'
        f'MAP(FILTER($A$4:$A,$A$4:$A<>""),LAMBDA(k,COUNTIFS({src}!$B$2:$B,k,{src}!$M$2:$M,"<>已取消")))))'
    )

    rows_data = [
        [
            "檢視維度",
            "日",
            "",
            "期間總時數",
            "=SUM(F4:F)",
            "期間總營收",
            "=SUM(G4:G)",
            '=SUM(H4:H)&" 筆"',
        ],
        ["", "", "", "", "", "", "", ""],
        [
            '=IF($B$1="月","月份",IF($B$1="週","週別 (週一~週日)","日期"))',
            "發球機時數",
            "發球機營收",
            "球場時數",
            "球場營收",
            "合計時數",
            "合計營收",
            "預約筆數",
        ],
        [
            dim_keys_formula,
            _dim_sumifs("I", "發球機-自主練習區"),
            _dim_sumifs("K", "發球機-自主練習區"),
            _dim_sumifs("I", "Pick Pick一個場地"),
            _dim_sumifs("K", "Pick Pick一個場地"),
            '=ARRAYFORMULA(IF($A$4:$A="","",$B$4:$B+$D$4:$D))',
            '=ARRAYFORMULA(IF($A$4:$A="","",$C$4:$C+$E$4:$E))',
            count_formula,
        ],
    ]

    _gspread_call_with_retry(
        lambda: pws.update(
            values=rows_data,
            range_name="A1:H4",
            value_input_option="USER_ENTERED",
        )
    )

    widths = [155, 100, 110, 100, 115, 105, 120, 90]
    reqs: list[dict[str, Any]] = [
        # B1 下拉選單：日 / 週 / 月
        {
            "setDataValidation": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 1,
                    "endColumnIndex": 2,
                },
                "rule": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [
                            {"userEnteredValue": "日"},
                            {"userEnteredValue": "週"},
                            {"userEnteredValue": "月"},
                        ],
                    },
                    "showCustomUi": True,
                    "strict": True,
                },
            }
        },
        # 凍結前 3 列（控制列 + 空白列 + 標題列）
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": pivot_sheet_id,
                    "gridProperties": {"frozenRowCount": 3},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        },
        # 全表字型
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 500,
                    "startColumnIndex": 0,
                    "endColumnIndex": 8,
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
        },
        # Row 1 控制列底色與加粗
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": 8,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {
                            "red": 0.949,
                            "green": 0.957,
                            "blue": 0.973,
                        },
                        "textFormat": {
                            "fontFamily": "Microsoft JhengHei",
                            "fontSize": 11,
                            "bold": True,
                        },
                        "horizontalAlignment": "CENTER",
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)",
            }
        },
        # B1 下拉切換格醒目淡黃底色
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 1,
                    "endColumnIndex": 2,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {
                            "red": 1.0,
                            "green": 0.949,
                            "blue": 0.8,
                        },
                        "horizontalAlignment": "CENTER",
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,horizontalAlignment)",
            }
        },
        # E1 (期間總時數) 與 G1 (期間總營收) 數值格式
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 4,
                    "endColumnIndex": 5,
                },
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "NUMBER", "pattern": '0.0" 小時"'},
                    }
                },
                "fields": "userEnteredFormat.numberFormat",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 6,
                    "endColumnIndex": 7,
                },
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "CURRENCY", "pattern": "$#,##0"},
                    }
                },
                "fields": "userEnteredFormat.numberFormat",
            }
        },
        # Row 2 間隔列高縮小
        {
            "updateDimensionProperties": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "dimension": "ROWS",
                    "startIndex": 1,
                    "endIndex": 2,
                },
                "properties": {"pixelSize": 10},
                "fields": "pixelSize",
            }
        },
        # Row 3 表格標題列
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 2,
                    "endRowIndex": 3,
                    "startColumnIndex": 0,
                    "endColumnIndex": 8,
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
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)",
            }
        },
        # 合計時數(F) 與 合計營收(G) 加粗
        {
            "repeatCell": {
                "range": {
                    "sheetId": pivot_sheet_id,
                    "startRowIndex": 3,
                    "endRowIndex": 500,
                    "startColumnIndex": 5,
                    "endColumnIndex": 7,
                },
                "cell": {
                    "userEnteredFormat": {
                        "textFormat": {
                            "fontFamily": "Microsoft JhengHei",
                            "fontSize": 10,
                            "bold": True,
                        },
                    }
                },
                "fields": "userEnteredFormat.textFormat",
            }
        },
    ]
    # 時數欄 (B=1, D=3, F=5)
    for hr_col in (1, 3, 5):
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": pivot_sheet_id,
                        "startRowIndex": 3,
                        "endRowIndex": 500,
                        "startColumnIndex": hr_col,
                        "endColumnIndex": hr_col + 1,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {"type": "NUMBER", "pattern": "0.0"},
                            "horizontalAlignment": "RIGHT",
                        }
                    },
                    "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                }
            }
        )
    # 營收欄 (C=2, E=4, G=6)
    for rev_col in (2, 4, 6):
        reqs.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": pivot_sheet_id,
                        "startRowIndex": 3,
                        "endRowIndex": 500,
                        "startColumnIndex": rev_col,
                        "endColumnIndex": rev_col + 1,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {"type": "CURRENCY", "pattern": "$#,##0"},
                            "horizontalAlignment": "RIGHT",
                        }
                    },
                    "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                }
            }
        )
    for idx, px in enumerate(widths):
        reqs.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": pivot_sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": idx,
                        "endIndex": idx + 1,
                    },
                    "properties": {"pixelSize": px},
                    "fields": "pixelSize",
                }
            }
        )

    _gspread_call_with_retry(lambda: sh.batch_update({"requests": reqs}))
    return f"已建立可切換日/週/月之樞紐分頁「{pivot_name}」"


def main() -> None:
    parser = argparse.ArgumentParser(description="goBooking 球場預約時段記錄")
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使無異動也強制重寫試算表與格式",
    )
    parser.add_argument(
        "--rebuild-pivot",
        action="store_true",
        help="重建第 5 個工作表的樞紐分析表",
    )
    args = parser.parse_args()

    from google_sheets_export import (
        _ensure_worksheet,
        google_sheets_enabled,
        open_spreadsheet,
    )
    from scrape_fitbook import load_config

    cfg = load_config()
    if not google_sheets_enabled(cfg):
        print("未設定 Google 試算表或服務帳戶金鑰，略過。")
        return

    sh = open_spreadsheet(cfg)
    msg = sync_gobooking_to_sheet(cfg, sh, force_write=args.force)
    print(msg or "goBooking 未啟用或無設定場地。")

    sheet_name = (cfg.get("gobooking_sheet_name") or GOBOOKING_SHEET_DEFAULT).strip()
    src_ws = _ensure_worksheet(sh, sheet_name, rows=2000, cols=len(GOBOOKING_COLUMNS))
    pmsg = ensure_gobooking_pivot_sheet(cfg, sh, src_ws, force=args.rebuild_pivot)
    print(pmsg)


if __name__ == "__main__":
    main()
