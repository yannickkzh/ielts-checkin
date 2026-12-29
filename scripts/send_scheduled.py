# -*- coding: utf-8 -*-
"""
GitHub Actions scheduled DingTalk notifier for ielts-checkin.
Reads ONLY encrypted `status.enc.json` and public `phrases.js`.
Secrets are supplied via GitHub Repository Secrets (never printed).
Sleep time notifications are intentionally omitted per user preference.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENC_PATH = os.path.join(ROOT, "status.enc.json")
PHRASES_PATH = os.path.join(ROOT, "phrases.js")
CST = dt.timezone(dt.timedelta(hours=8))


def load_snapshot(passcode: str) -> Dict[str, Any]:
    with open(ENC_PATH, "r", encoding="utf-8") as f:
        env = json.load(f)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=base64.b64decode(env["salt"]),
        iterations=int(env.get("iter") or 200000),
    )
    key = kdf.derive(passcode.encode("utf-8"))
    pt = AESGCM(key).decrypt(base64.b64decode(env["iv"]), base64.b64decode(env["ct"]), None)
    return json.loads(pt.decode("utf-8"))


def pick_phrase(kind: str, done: int, total: int, left: int) -> str:
    try:
        raw = open(PHRASES_PATH, "r", encoding="utf-8").read()
        if kind == "praise":
            m = re.search(r"praise\s*:\s*(\[[\s\S]*?\])\s*,\s*remind\s*:", raw)
        else:
            m = re.search(r"remind\s*:\s*(\[[\s\S]*?\])\s*\}", raw)
        pool = json.loads(m.group(1)) if m else []
        if pool:
            tpl = str(random.choice(pool))
            return tpl.replace("{done}", str(done)).replace("{total}", str(total)).replace("{left}", str(left))
    except Exception:
        pass
    return "继续按自己的节奏稳步推进！" if kind == "praise" else f"保底还差 {left} 项，先挑最简单的动起来吧。"


def sign_webhook(webhook: str, secret: str) -> str:
    if not secret:
        return webhook
    ts = str(round(time.time() * 1000))
    mac = hmac.new(secret.encode("utf-8"), f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(mac))
    sep = "&" if "?" in webhook else "?"
    return f"{webhook}{sep}timestamp={ts}&sign={sign}"


def send_dingtalk(webhook: str, secret: str, monitor_url: str, title: str, lines: List[str]) -> None:
    body_lines = [f"### {title}", ""] + lines
    if monitor_url:
        body_lines.extend(["", f"---\n[查看今日清单]({monitor_url})"])
    payload = json.dumps({
        "msgtype": "markdown",
        "markdown": {"title": title, "text": "\n".join(body_lines)},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        sign_webhook(webhook, secret),
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if res.get("errcode") != 0:
        raise RuntimeError(f"DingTalk returned errcode={res.get('errcode')}")
    print(f"SEND_OK: mode={os.environ.get('EVENT_MODE', '')}")


def determine_mode(now_cst: dt.datetime) -> str:
    explicit = (os.environ.get("EVENT_MODE") or "").strip().lower()
    if explicit in ("morning", "nudge", "nightly", "weekly", "test"):
        return explicit
    hm = (now_cst.hour, now_cst.minute)
    if now_cst.weekday() == 6 and 20 <= hm[0] <= 21:
        return "weekly"
    if 8 <= hm[0] <= 11:
        return "morning"
    if 15 <= hm[0] <= 17:
        return "nudge"
    if hm[0] >= 22 or hm[0] <= 1:
        return "nightly"
    return "morning"


def main() -> int:
    webhook = (os.environ.get("DINGTALK_WEBHOOK") or "").strip()
    secret = (os.environ.get("DINGTALK_SECRET") or "").strip()
    passcode = (os.environ.get("MONITOR_PASSCODE") or "").strip()
    base_url = (os.environ.get("MONITOR_BASE_URL") or "").strip()
    if not webhook or not passcode:
        print("MISSING_SECRETS", file=sys.stderr)
        return 1

    monitor_url = f"{base_url}#k={urllib.parse.quote(passcode, safe='')}" if base_url else ""
    now_cst = dt.datetime.now(CST)
    cutoff = 4
    eff_date = (now_cst - dt.timedelta(hours=cutoff)).date().isoformat()
    mode = determine_mode(now_cst)

    snap = load_snapshot(passcode)
    days = snap.get("days") or {}
    day_key = eff_date if eff_date in days else (snap.get("study_date") or "")
    day = days.get(day_key) or {"summary": {"total": 0, "done": 0, "must_total": 0, "must_done": 0, "done_minutes": 0, "total_minutes": 0}, "tasks": []}
    s = day.get("summary") or {}
    total = int(s.get("total") or 0)
    done = int(s.get("done") or 0)
    must_total = int(s.get("must_total") or 0)
    must_done = int(s.get("must_done") or 0)
    left_must = max(0, must_total - must_done)
    cd = snap.get("exam_countdown_days")
    cd_txt = f" · 距考试 **{cd}** 天" if isinstance(cd, int) and cd >= 0 else ""

    if mode == "test":
        send_dingtalk(webhook, secret, monitor_url, "云端定时机器人测试 ✓", [
            "- GitHub Actions 云端定时已连通，**电脑关机也能准点播报**",
            f"- 今日清单进度：**{done}/{total}**（保底 **{must_done}/{must_total}**）{cd_txt}",
            "- 已按设置**关闭睡眠时间播报**",
        ])
        return 0

    if mode == "morning":
        if total == 0:
            print("SKIP_MORNING_NO_TASKS")
            return 0
        lines = [f"- 今日共 **{total}** 项（保底 **{must_total}** 项）{cd_txt}"]
        must_tasks = [t for t in (day.get("tasks") or []) if t.get("priority") != "boost"]
        for t in must_tasks[:5]:
            mark = "✅" if t.get("done") else "⬜"
            lines.append(f"- {mark} {t.get('title', '')}（{t.get('minutes', 30)}m）")
        send_dingtalk(webhook, secret, monitor_url, f"早安 · 今日作战清单（{day_key[5:]}）", lines)
        return 0

    if mode == "nudge":
        lf = snap.get("live_focus") or {}
        if done > 0 or int(s.get("done_minutes") or 0) > 0 or lf.get("running"):
            print("SKIP_NUDGE_ALREADY_ACTIVE")
            return 0
        msg = pick_phrase("remind", done, total, left_must)
        send_dingtalk(webhook, secret, monitor_url, "下午温柔提醒", [
            f"- 今天还没开动哦，保底还剩 **{left_must}** 项{cd_txt}",
            f"- {msg}",
        ])
        return 0

    if mode == "nightly":
        kind = "praise" if (must_total > 0 and must_done >= must_total) else "remind"
        tail = pick_phrase(kind, done, total, left_must)
        send_dingtalk(webhook, secret, monitor_url, f"今日收工战报（{day_key[5:]}）", [
            f"- 任务进度：**{done}/{total}**（保底 **{must_done}/{must_total}**）",
            f"- 已完成任务时长：**{int(s.get('done_minutes') or 0)}/{int(s.get('total_minutes') or 0)}m**",
            f"- {tail}",
        ])
        return 0

    if mode == "weekly":
        w_dots = snap.get("week_dots") or []
        pass_days = sum(1 for w in w_dots if w.get("status") == "done")
        streak = int(snap.get("streak_days") or 0)
        cheer = pick_phrase("praise", pass_days, 7, max(0, 7 - pass_days))
        send_dingtalk(webhook, secret, monitor_url, "本周雅思学习周报", [
            f"- 本周保底达标：**{pass_days}/7 天**",
            f"- 当前连续达标：**{streak} 天**{cd_txt}",
            f"- {cheer}",
        ])
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
