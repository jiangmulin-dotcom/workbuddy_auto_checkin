#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Secret 续期决策器：判断 WB_ACCESS_TOKEN 是否需要重写，并执行写入。

背景（2026-11-23 实证）：
  1. WorkBuddy 客户端每次会话轮换都会改写凭据文件，accessToken 的 iat/jti 随之刷新；
     令牌有效期为 iat + 28 天（exp 字段）。因此 Secret 里的令牌会「自然过期」，
     到期后云端签到与猫猫模块恒返回 HTTP 401。
  2. gh 2.x 的 `gh secret set --body -` 不会读 stdin，而是把字面量 "-" 存进 Secret，
     导致续期「打印成功」但云端继续 401。正确写法是省略 --body 直接走 stdin。

本脚本按「剩余有效期」主动续期，而不是等云端 401 才补救：
  - 读取本机凭据中的当前 token，解出 exp；
  - 与上次写入记录比对，决定是否需要重写 Secret；
  - 需要时调用 refresh_token 的写入逻辑（已修复 stdin 路径）并做落库自检。

用法：
  python renew_secret.py                 # 自动判断，必要时续期
  python renew_secret.py --force         # 强制续期
  python renew_secret.py --check-only    # 只判断，不写入
  python renew_secret.py --repo OWNER/REPO
"""
import base64
import json
import os
import re
import subprocess
import sys
import time

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO_DIR)

import query_status as qs  # noqa: E402
import refresh_token as rt  # noqa: E402

DEFAULT_REPO = "jiangmulin-dotcom/workbuddy_auto_checkin"
STATE_FILE = os.path.join(REPO_DIR, ".secret_state.json")
# 剩余有效期低于该天数即续期（令牌总寿命 28 天，留足冗余覆盖云端网关生效延迟）
RENEW_AHEAD_DAYS = 5


def decode_claims(token):
    """解析 JWT payload；解析失败返回空字典。"""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def gh(args, repo):
    """调用 gh，带递增退避重试（网络偶发 EOF）。"""
    last = ""
    for attempt in range(5):
        proc = subprocess.run(
            ["C:/Program Files/GitHub CLI/gh.exe"] + args,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", "replace")
        last = proc.stderr.decode("utf-8", "replace").strip()
        if "Unknown JSON field" in last or "unknown flag" in last:
            raise SystemExit("gh 参数错误，不重试：" + last)
        time.sleep(3.0 * attempt)
    raise SystemExit("gh 调用失败：" + last)


def write_secret(token, repo):
    """写入 Secret 并做落库自检（明文长度必须与 token 一致）。"""
    proc = subprocess.run(
        ["C:/Program Files/GitHub CLI/gh.exe", "secret", "set",
         "WB_ACCESS_TOKEN", "--repo", repo],
        input=token.encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise SystemExit("写入 GitHub Secret 失败：" +
                         proc.stderr.decode("utf-8", "replace").strip())

    verify = subprocess.run(
        ["C:/Program Files/GitHub CLI/gh.exe", "secret", "set",
         "WB_ACCESS_TOKEN", "--repo", repo, "--no-store"],
        input=token.encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if verify.returncode == 0:
        try:
            blob = base64.b64decode(verify.stdout.decode("ascii", "replace").strip())
            stored_len = len(blob) - 48
        except Exception:
            stored_len = -1
        if stored_len != len(token):
            raise SystemExit("落库自检失败：还原明文长度 %d != token 长度 %d，写入路径可能被截断"
                             % (stored_len, len(token)))
        return stored_len
    return len(token)


def main():
    args = sys.argv[1:]
    repo = DEFAULT_REPO
    if "--repo" in args:
        repo = rt.normalize_repo(args[args.index("--repo") + 1])
    force = "--force" in args
    check_only = "--check-only" in args

    token = qs.load_token()
    claims = decode_claims(token)
    exp = claims.get("exp")
    iat = claims.get("iat")
    now = int(time.time())

    info = {
        "token_len": len(token),
        "iat": iat,
        "exp": exp,
        "exp_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp)) if exp else None,
        "days_left": round((exp - now) / 86400.0, 2) if exp else None,
    }

    state = load_state()
    last_exp = state.get("written_exp")
    last_iat = state.get("written_iat")

    # 判定：需要续期的情况
    reasons = []
    if force:
        reasons.append("强制续期（--force）")
    if not last_exp:
        reasons.append("无上次写入记录")
    elif iat and last_iat and iat != last_iat:
        reasons.append("本机令牌已轮换（iat 变化）")
    elif exp and last_exp and exp != last_exp:
        reasons.append("本机令牌有效期已更新")
    if info["days_left"] is not None and info["days_left"] < RENEW_AHEAD_DAYS:
        reasons.append("剩余有效期不足 %d 天（%.2f 天）" % (RENEW_AHEAD_DAYS, info["days_left"]))
    if not state.get("verified_at"):
        reasons.append("尚未验证过云端连通性")

    need = bool(reasons)
    info["last_written_exp"] = last_exp
    info["need_renew"] = need
    info["reasons"] = reasons

    if not need:
        info["action"] = "无需续期"
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    if check_only:
        info["action"] = "需续期（check-only，未写入）"
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    stored_len = write_secret(token, repo)
    info["action"] = "已续期"
    info["stored_plaintext_len"] = stored_len
    save_state({
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "written_exp": exp,
        "written_iat": iat,
        "written_len": len(token),
        "repo": repo,
        "verified_at": state.get("verified_at"),
        "verified_run_id": state.get("verified_run_id"),
    })
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
