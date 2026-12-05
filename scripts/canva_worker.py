import os
import re
import json
import time
import base64
from urllib.parse import quote, unquote
from curl_cffi import requests

REDIS_URL = (os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
REDIS_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN") or ""
HOURS_24_MS = 24 * 60 * 60 * 1000
WARM_SECONDS = 90
DEFAULT_TEAM_ID = "team_default"
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

NOT_FOUND_ERROR_MSG = (
    "We couldn't find this email in the Canva team yet. "
    "Please click '1. Join Team (Student)' first, make sure you are signed into Canva "
    "with this exact email, and try again."
)


def redis_cmd(*args):
    resp = requests.post(
        REDIS_URL,
        headers={"Authorization": f"Bearer {REDIS_TOKEN}", "Content-Type": "application/json"},
        json=list(args),
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("result")


def redis_hgetall(key):
    raw = redis_cmd("HGETALL", key)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    out = {}
    for i in range(0, len(raw), 2):
        out[raw[i]] = raw[i + 1]
    return out


def save_status(ok, message, processed=0):
    payload = {
        "ok": ok,
        "message": message,
        "processed": processed,
        "updatedAt": int(time.time() * 1000),
    }
    redis_cmd("SET", "canva_worker_status", json.dumps(payload))
    print(f"[WORKER STATUS] ok={ok} processed={processed} msg={message}")


def save_team_status(team_id, ok, message):
    payload = {
        "ok": ok,
        "message": message,
        "updatedAt": int(time.time() * 1000),
    }
    redis_cmd("HSET", "canva_team_statuses", team_id, json.dumps(payload))
    print(f"[TEAM {team_id}] ok={ok} msg={message}")


def get_team_cookie(team_id):
    cookie = redis_cmd("GET", f"canva_team_cookie:{team_id}")
    if cookie:
        return str(cookie).strip()
    if team_id == DEFAULT_TEAM_ID:
        legacy = redis_cmd("GET", "canva_admin_cookie") or os.environ.get("CANVA_COOKIE", "")
        if legacy:
            return str(legacy).strip()
    return ""


def parse_cookies(cookie_str):
    cookies = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def decode_cau(cau_val):
    try:
        raw = unquote(cau_val)
        pad = "=" * ((4 - len(raw) % 4) % 4)
        data = json.loads(base64.b64decode(raw + pad).decode("utf-8"))
        return data.get("A", ""), data.get("B", "")
    except Exception:
        return "", ""


def build_headers(cookie_str, request_name):
    cdict = parse_cookies(cookie_str)
    caz = unquote(cdict.get("CAZ", ""))
    cau = unquote(cdict.get("CAU", ""))
    cb = unquote(cdict.get("CB", ""))
    user_id, brand_from_cau = decode_cau(cau)
    brand_id = cb or brand_from_cau

    if not caz or not brand_id:
        raise ValueError("Canva cookie is missing CAZ or CB. Please paste a fresh full cookie.")

    headers = {
        "Accept": "*/*",
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://www.canva.com",
        "Referer": "https://www.canva.com/settings/people",
        "Cookie": cookie_str,
        "X-Canva-Accept-Prefix": "no-prefix",
        "X-Canva-Active-User": cau,
        "X-Canva-App": "home",
        "X-Canva-Authz": caz,
        "X-Canva-Brand": brand_id,
        "X-Canva-Locale": "en-GB",
        "X-Canva-Request": request_name,
    }
    if user_id:
        headers["X-Canva-User"] = user_id
    return headers, brand_id


def parse_canva_json(text):
    cleaned = text.lstrip()
    if cleaned.startswith(")]}'"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[4:]
    return json.loads(cleaned)


def normalize_email(email):
    e = str(email or "").strip().lower()
    if "@" not in e:
        return e
    local, domain = e.split("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def extract_user_id(item):
    if not isinstance(item, dict):
        return None
    return item.get("A") or item.get("id") or item.get("userId")


def item_matches_email(item, email_low, norm_target):
    blob = json.dumps(item).lower()
    if email_low in blob:
        return True
    for found in EMAIL_RE.findall(blob):
        if normalize_email(found) == norm_target:
            return True
    return False


def fetch_search_page(session, headers, url):
    resp = session.get(url, headers=headers, timeout=25)
    if resp.status_code in (401, 403):
        raise RuntimeError(f"Canva Auth/Cloudflare block ({resp.status_code}). Cookie may have expired.")
    resp.raise_for_status()
    return parse_canva_json(resp.text)


def find_member_id(session, cookie_str, email, allow_full_scan=True):
    headers, brand_id = build_headers(cookie_str, "searchbrandmembers")
    email_low = email.strip().lower()
    norm_target = normalize_email(email_low)
    prefix_low = email_low.split("@")[0]

    print(f"[DEBUG] Searching {email_low} in brand={brand_id}")

    search_urls = [
        ("email_true", f"https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail=true&projection=B&projection=C&projection=D&limit=50&query={quote(email_low)}"),
        ("email_bare", f"https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail&projection=B&projection=C&projection=D&limit=50&query={quote(email_low)}"),
        ("prefix", f"https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail=true&projection=B&projection=C&projection=D&limit=50&query={quote(prefix_low)}"),
    ]

    for tag, url in search_urls:
        data = fetch_search_page(session, headers, url)
        results = data.get("results") or []
        sample = json.dumps(results[0])[:220] if results else "EMPTY"
        print(f"[DEBUG] query={tag} keys={list(data.keys())} count={len(results)} sample={sample}")

        for item in results:
            if item_matches_email(item, email_low, norm_target):
                uid = extract_user_id(item)
                if uid:
                    return uid

        if tag in ("email_true", "email_bare") and len(results) == 1:
            uid = extract_user_id(results[0])
            if uid:
                return uid

    if not allow_full_scan:
        return None

    base_list_url = "https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail=true&projection=B&projection=C&projection=D&limit=100"
    continuation = None
    seen_tokens = set()
    total_scanned = 0

    for page in range(1, 16):
        url = f"{base_list_url}&continuation={quote(str(continuation))}" if continuation else base_list_url
        data = fetch_search_page(session, headers, url)
        results = data.get("results") or []
        total_scanned += len(results)

        if page == 1:
            sample = json.dumps(results[0])[:220] if results else "EMPTY"
            non_result_meta = {k: str(v)[:60] for k, v in data.items() if k != "results"}
            print(f"[DEBUG] fullscan page=1 count={len(results)} meta={non_result_meta} sample={sample}")

        for item in results:
            if item_matches_email(item, email_low, norm_target):
                uid = extract_user_id(item)
                if uid:
                    return uid

        next_token = data.get("continuation") or data.get("nextContinuation") or data.get("cursor") or data.get("next")
        if not next_token or next_token in seen_tokens or len(results) == 0:
            break
        seen_tokens.add(next_token)
        continuation = next_token
        time.sleep(0.35)

    print(f"[DEBUG] fullscan finished total_scanned={total_scanned} for {email_low}")
    return None


def find_member_across_other_teams(exclude_team_id, email):
    all_teams = redis_hgetall("portal_teams")
    for tid in all_teams.keys():
        if tid == exclude_team_id:
            continue
        other_cookie = get_team_cookie(tid)
        if not other_cookie:
            continue
        try:
            other_sess = requests.Session(impersonate="chrome")
            uid = find_member_id(other_sess, other_cookie, email, allow_full_scan=False)
            if uid:
                return tid, other_cookie, other_sess, uid
        except Exception:
            continue
    return None, None, None, None


def update_member_role(session, cookie_str, canva_user_id, target_role):
    headers, brand_id = build_headers(cookie_str, "updatebrandmembers")
    url = "https://www.canva.com/_ajax/profile/brands/members"
    payload = {
        "brand": brand_id,
        "update": {canva_user_id: target_role},
        "sendBrandMemberRemovedMessage": True,
    }
    resp = session.post(url, headers=headers, json=payload, timeout=25)
    if resp.status_code in (401, 403):
        raise RuntimeError(f"Role update blocked ({resp.status_code}). Please refresh the team cookie.")
    resp.raise_for_status()
    return True


def process_once():
    all_raw = redis_hgetall("portal_users")
    now = int(time.time() * 1000)

    grouped = {}
    for email, val in all_raw.items():
        user = json.loads(val) if isinstance(val, str) else val
        role = user.get("role")
        expires_at = int(user.get("expiresAt") or 0)

        need_action = None
        if role == "pending_teacher":
            need_action = "DESIGNER"
        elif role == "teacher" and expires_at > 0 and now >= expires_at:
            need_action = "MEMBER"

        if not need_action:
            continue

        team_id = user.get("teamId") or DEFAULT_TEAM_ID
        grouped.setdefault(team_id, []).append((email, user, need_action))

    if not grouped:
        return 0, []

    total_processed = 0
    team_errors = []

    for team_id, tasks in grouped.items():
        cookie_str = get_team_cookie(team_id)
        if not cookie_str:
            msg = f"Cookie missing for {team_id}. Please add this account's cookie in Admin Panel."
            save_team_status(team_id, False, msg)
            team_errors.append(f"{team_id}: No cookie")
            continue

        session = requests.Session(impersonate="chrome")
        team_processed = 0

        try:
            for email, user, need_action in tasks:
                print(f"[{team_id}] Processing {email} -> {need_action}")
                active_session = session
                active_cookie = cookie_str
                canva_uid = user.get("canvaUserId")

                if not canva_uid:
                    canva_uid = find_member_id(session, cookie_str, email, allow_full_scan=True)

                    if not canva_uid:
                        alt_tid, alt_cookie, alt_sess, alt_uid = find_member_across_other_teams(team_id, email)
                        if alt_uid:
                            print(f"[{team_id}] Found {email} in {alt_tid} instead — syncing teamId.")
                            user["teamId"] = alt_tid
                            canva_uid = alt_uid
                            active_cookie = alt_cookie
                            active_session = alt_sess

                    if not canva_uid:
                        user["lastError"] = NOT_FOUND_ERROR_MSG
                        if need_action == "DESIGNER":
                            user["role"] = "student"
                        redis_cmd("HSET", "portal_users", email, json.dumps(user))
                        print(f"[{team_id}] Member not found in Canva: {email}")
                        continue

                    user["canvaUserId"] = canva_uid

                update_member_role(active_session, active_cookie, canva_uid, need_action)

                if need_action == "DESIGNER":
                    user["role"] = "teacher"
                    user["activatedAt"] = now
                    user["expiresAt"] = now + HOURS_24_MS
                    user["unlockCount"] = int(user.get("unlockCount") or 0) + 1
                    user["lastError"] = ""
                    user["history"] = [
                        {
                            "title": "Auto-Upgraded to Teacher (24h Download Unlocked)",
                            "type": "Auto Worker",
                            "time": now,
                            "badge": "24H ACTIVE",
                        }
                    ] + (user.get("history") or [])[:14]
                else:
                    user["role"] = "student"
                    user["lastError"] = ""
                    user["history"] = [
                        {
                            "title": "24h Expired — Auto-Locked Back to Student",
                            "type": "Auto Worker",
                            "time": now,
                            "badge": "STUDENT",
                        }
                    ] + (user.get("history") or [])[:14]

                redis_cmd("HSET", "portal_users", email, json.dumps(user))
                team_processed += 1
                total_processed += 1
                time.sleep(3)

            save_team_status(team_id, True, f"Updated {team_processed} user(s) OK.")
        except Exception as e:
            err_msg = str(e)
            save_team_status(team_id, False, err_msg)
            team_errors.append(f"{team_id}: {err_msg}")
            continue

    return total_processed, team_errors


def main():
    if not REDIS_URL or not REDIS_TOKEN:
        raise RuntimeError("Missing KV_REST_API_URL or KV_REST_API_TOKEN")

    total_processed = 0
    last_errors = []
    start = time.time()

    try:
        while True:
            count, errs = process_once()
            total_processed += count
            if errs:
                last_errors = errs
            if count > 0:
                save_status(
                    len(errs) == 0,
                    f"Updated {total_processed} user(s)." + (f" Warnings: {' | '.join(errs)}" if errs else ""),
                    total_processed,
                )
            if time.time() - start >= WARM_SECONDS:
                break
            time.sleep(5)

        if last_errors:
            save_status(False, " | ".join(last_errors)[:400], total_processed)
        elif total_processed == 0:
            save_status(True, "Worker OK — No pending or expired users.", 0)
    except Exception as e:
        save_status(False, str(e), total_processed)
        raise


if __name__ == "__main__":
    main()
