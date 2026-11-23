#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读查询 Buddy 加油站实时状态：签到状态 + 猫猫旅行状态。
不调用任何写接口（不领取、不派猫），仅用于兜底任务汇报。
"""
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
import refresh_token as rt  # noqa: E402

ENDPOINT = "https://copilot.tencent.com"


def load_token():
    auth_file = rt.find_auth_file()
    if not auth_file:
        raise SystemExit("未找到凭据文件")
    session = rt.load_session(auth_file)
    token = session.get("auth", {}).get("accessToken")
    if not token:
        raise SystemExit("凭据缺少 accessToken")
    if not isinstance(token, str):
        token = rt.run_helper(rt.find_runtime(), {"operation": "decrypt", "value": token})["accessToken"]
    return token


def req(url, headers, method="GET", payload=None, attempt=0):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    r = urllib.request.Request(url, data=body, headers=headers, method=method)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(r, timeout=20, context=ctx) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw[:300]}
    except Exception as e:
        if attempt < 2:
            import time
            time.sleep(2)
            return req(url, headers, method, payload, attempt + 1)
        return -1, {"err": str(e)}


def dig(o, *keys):
    for k in keys:
        if isinstance(o, dict) and k in o:
            o = o[k]
        else:
            return None
    return o


def main():
    token = load_token()
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer %s" % token,
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy",
    }
    out = {}

    # 1) 签到状态（只读查询接口，不领取）
    sc, sb = req(ENDPOINT + "/v2/billing/meter/checkin-activity-status", headers, "POST")
    s = dig(sb, "data") or {}
    out["checkin"] = {
        "http": sc,
        "today_checked_in": s.get("today_checked_in"),
        "streak_days": s.get("streak_days"),
        "today_credit": s.get("today_credit"),
        "total_credits": s.get("total_credits"),
        "week_checkin_days": s.get("week_checkin_days"),
        "checkin_dates": (s.get("checkin_dates") or [])[:6],
    }

    # 2) 猫猫旅行状态（纯 GET）
    bc, bb = req(ENDPOINT + "/v2/activity/growth/buddy/travel/status", headers)
    b = dig(bb, "data") or {}
    loc = dig(b, "location") or {}
    out["buddy"] = {
        "http": bc,
        "state": b.get("state"),
        "location": loc.get("name"),
        "depart_at": b.get("depart_at"),
        "arrive_at": b.get("arrive_at"),
        "server_now": b.get("server_now"),
        "daily_limit_reached": b.get("daily_limit_reached"),
        "letter": bool(b.get("letter")),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
