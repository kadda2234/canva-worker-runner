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


class AuthCookieError(RuntimeError):
    """Raised when Canva rejects the team cookie (401/403 or missing CAZ/CB)."""


class UserActionError(RuntimeError):
    """Raised when a single user's role update fails (e.g. user left the team)."""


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


def fetch_users_by_emails(emails):
    if not emails:
        return {}
    out = {}
    chunk_size = 100
    for i in range(0, len(emails), chunk_size):
        chunk = emails[i : i + chunk_size]
        vals = redis_cmd("HMGET", "portal_users", *chunk) or []
        for em, raw in zip(chunk, vals):
            if raw:
                try:
                    out[em] = json.loads(raw) if isinstance(raw, str) else raw
                except Exception:
                    pass
    return out


def ensure_queue_migrated():
    if redis_cmd("GET", "dc_q:migrated_v1"):
        return
    all_raw = redis_hgetall("portal_users")
    for email, val in all_raw.items():
        try:
            user = json.loads(val) if isinstance(val, str) else val
        except Exception:
            continue
        if not isinstance(user, dict):
            continue
        role = user.get("role")
        expires_at = int(user.get("expiresAt") or 0)
        if role == "pending_teacher":
            redis_cmd("SADD", "dc_q:pending", email)
        elif role == "teacher" and expires_at > 0:
            redis_cmd("ZADD", "dc_q:expiring", expires_at, email)
    redis_cmd("SET", "dc_q:migrated_v1", "1")
    print("[QUEUE] One-time migration to dc_q completed.")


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
        raise AuthCookieError("Canva cookie is missing CAZ or CB. Please paste a fresh full cookie.")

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
    if item.get("A"):
        return item.get("A")
    user_obj = (item.get("C") or {}).get("user") if isinstance(item.get("C"), dict) else None
    if isinstance(user_obj, dict) and user_obj.get("id"):
        return user_obj.get("id")
    return item.get("id") or item.get("userId")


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
        raise AuthCookieError(f"Canva Auth/Cloudflare block ({resp.status_code}). Cookie may have expired.")
    resp.raise_for_status()
    return parse_canva_json(resp.text)


def find_member_id(session, cookie_str, email):
    headers, brand_id = build_headers(cookie_str, "searchbrandmembers")
    email_low = email.strip().lower()
    norm_target = normalize_email(email_low)
    prefix_low = email_low.split("@")[0]

    # Exact Canva People search parameter: profileInformationQuery
    queries = [email_low]
    if norm_target != email_low:
        queries.append(norm_target)

    for q_val in queries:
        url = (
            "https://www.canva.com/_ajax/profilesearch/search_brand_members"
            f"?profileInformationQuery={quote(q_val)}&searchEmail&projection=B&projection=C&projection=D&limit=50"
        )
        data = fetch_search_page(session, headers, url)
        results = data.get("results") or []
        print(f"[SEARCH] brand={brand_id} query={q_val} count={len(results)}")

        if len(results) == 0:
            continue

        for item in results:
            if item_matches_email(item, email_low, norm_target):
                uid = extract_user_id(item)
                if uid:
                    return uid

        # Exact email query returned a single member (Canva hides email field in projection=B,C,D)
        if len(results) == 1:
            uid = extract_user_id(results[0])
            if uid:
                return uid

        for item in results:
            blob = json.dumps(item).lower()
            if f'"{prefix_low}"' in blob or prefix_low in blob:
                uid = extract_user_id(item)
                if uid:
                    return uid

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
            uid = find_member_id(other_sess, other_cookie, email)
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
        raise AuthCookieError(f"Role update blocked ({resp.status_code}). Please refresh the team cookie.")
    if resp.status_code in (400, 404):
        raise UserActionError(f"Canva rejected role update ({resp.status_code}) — member may have left the team.")
    resp.raise_for_status()
    return True


def process_once(failed_teams):
    now = int(time.time() * 1000)

    pending_emails = redis_cmd("SMEMBERS", "dc_q:pending") or []
    expired_emails = redis_cmd("ZRANGEBYSCORE", "dc_q:expiring", 0, now) or []
    candidates = list(dict.fromkeys(list(pending_emails) + list(expired_emails)))

    if not candidates:
        return 0, []

    pending_set = set(pending_emails)
    expired_set = set(expired_emails)
    users_map = fetch_users_by_emails(candidates)

    grouped = {}
    for email in candidates:
        user = users_map.get(email)
        if not user:
            if email in pending_set:
                redis_cmd("SREM", "dc_q:pending", email)
            if email in expired_set:
                redis_cmd("ZREM", "dc_q:expiring", email)
            continue

        role = user.get("role")
        expires_at = int(user.get("expiresAt") or 0)

        need_action = None
        if role == "pending_teacher":
            need_action = "DESIGNER"
        elif role == "teacher" and expires_at > 0 and now >= expires_at:
            need_action = "MEMBER"

        if not need_action:
            if email in pending_set and role != "pending_teacher":
                redis_cmd("SREM", "dc_q:pending", email)
            if email in expired_set:
                if role == "teacher" and expires_at > now:
                    redis_cmd("ZADD", "dc_q:expiring", expires_at, email)
                else:
                    redis_cmd("ZREM", "dc_q:expiring", email)
            continue

        team_id = user.get("teamId") or DEFAULT_TEAM_ID
        if team_id in failed_teams:
            continue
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
            failed_teams.add(team_id)
            continue

        session = requests.Session(impersonate="chrome")
        team_processed = 0

        try:
            for email, user, need_action in tasks:
                print(f"[{team_id}] Processing {email} -> {need_action}")
                try:
                    active_session = session
                    active_cookie = cookie_str
                    canva_uid = user.get("canvaUserId")

                    if not canva_uid:
                        canva_uid = find_member_id(session, cookie_str, email)

                        if not canva_uid:
                            alt_tid, alt_cookie, alt_sess, alt_uid = find_member_across_other_teams(team_id, email)
                            if alt_uid:
                                print(f"[{team_id}] Found {email} in {alt_tid} instead — syncing teamId.")
                                user["teamId"] = alt_tid
                                canva_uid = alt_uid
                                active_cookie = alt_cookie
                                active_session = alt_sess

                        if not canva_uid:
                            user["lastError"] = (
                                NOT_FOUND_ERROR_MSG
                                if need_action == "DESIGNER"
                                else "Account not found in Canva team — reset to Student."
                            )
                            user["role"] = "student"
                            redis_cmd("HSET", "portal_users", email, json.dumps(user))
                            redis_cmd("SREM", "dc_q:pending", email)
                            redis_cmd("ZREM", "dc_q:expiring", email)
                            print(f"[{team_id}] Member not found in Canva: {email}")
                            continue

                        user["canvaUserId"] = canva_uid

                    update_member_role(active_session, active_cookie, canva_uid, need_action)

                    if need_action == "DESIGNER":
                        new_expires = now + HOURS_24_MS
                        user["role"] = "teacher"
                        user["activatedAt"] = now
                        user["expiresAt"] = new_expires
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
                        redis_cmd("HSET", "portal_users", email, json.dumps(user))
                        redis_cmd("SREM", "dc_q:pending", email)
                        redis_cmd("ZADD", "dc_q:expiring", new_expires, email)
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
                        redis_cmd("ZREM", "dc_q:expiring", email)
                        redis_cmd("SREM", "dc_q:pending", email)

                    team_processed += 1
                    total_processed += 1
                    time.sleep(3)
                except AuthCookieError:
                    raise
                except UserActionError as ue:
                    print(f"[{team_id}] User action error for {email}: {ue}")
                    user["role"] = "student"
                    user["canvaUserId"] = None
                    user["lastError"] = str(ue)
                    redis_cmd("HSET", "portal_users", email, json.dumps(user))
                    redis_cmd("SREM", "dc_q:pending", email)
                    redis_cmd("ZREM", "dc_q:expiring", email)
                    continue
                except Exception as ue:
                    print(f"[{team_id}] Transient error for {email}: {ue}")
                    continue

            if team_processed > 0:
                save_team_status(team_id, True, f"Updated {team_processed} user(s) OK.")
        except AuthCookieError as e:
            err_msg = str(e)
            save_team_status(team_id, False, err_msg)
            team_errors.append(f"{team_id}: {err_msg}")
            failed_teams.add(team_id)
            continue

    return total_processed, team_errors


def main():
    if not REDIS_URL or not REDIS_TOKEN:
        raise RuntimeError("Missing KV_REST_API_URL or KV_REST_API_TOKEN")

    got_warm = redis_cmd("SET", "dc_worker_warm", "1", "EX", 45, "NX")
    if not got_warm:
        print("[WORKER] Another worker instance is already active — exiting cleanly.")
        return

    total_processed = 0
    last_errors = []
    failed_teams = set()
    start = time.time()

    try:
        ensure_queue_migrated()

        while True:
            redis_cmd("SET", "dc_worker_warm", "1", "EX", 45)
            count, errs = process_once(failed_teams)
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
    finally:
        try:
            redis_cmd("DEL", "dc_worker_warm", "dc_worker_dispatch_lock")
        except Exception:
            pass


if __name__ == "__main__":
    main()
