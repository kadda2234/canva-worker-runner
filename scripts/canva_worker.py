import os
import json
import time
import base64
from urllib.parse import quote, unquote
from curl_cffi import requests

REDIS_URL = (os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
REDIS_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN") or ""
HOURS_24_MS = 24 * 60 * 60 * 1000
WARM_SECONDS = 75
DEFAULT_TEAM_ID = "team_default"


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
        raise ValueError("Canva Cookie eke CAZ ho CB adui. Aluth full cookie ekak paste karanna.")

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


def find_member_id(session, cookie_str, email):
    headers, _ = build_headers(cookie_str, "searchbrandmembers")
    urls = [
        f"https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail&projection=B&projection=C&projection=D&limit=50&query={quote(email)}",
        "https://www.canva.com/_ajax/profilesearch/search_brand_members?searchEmail&projection=B&projection=C&projection=D&limit=100",
    ]
    email_low = email.lower()
    prefix_low = email_low.split("@")[0]

    for idx, url in enumerate(urls):
        resp = session.get(url, headers=headers, timeout=25)
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Canva Auth/Cloudflare block ({resp.status_code}). Cookie expire wela wenna puluwan.")
        resp.raise_for_status()
        data = parse_canva_json(resp.text)
        results = data.get("results") or []

        for item in results:
            blob = json.dumps(item).lower()
            if email_low in blob:
                return item.get("A")

        if idx == 0 and len(results) == 1 and results[0].get("A"):
            return results[0].get("A")

        for item in results:
            blob = json.dumps(item).lower()
            if f'"{prefix_low}"' in blob or f"{prefix_low}" in blob:
                return item.get("A")

    return None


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
        raise RuntimeError(f"Role update blocked ({resp.status_code}). Cookie refresh karanna.")
    resp.raise_for_status()
    return True


def migrate_queues_once():
    # Runs only once ever to move existing pending/active users into the fast Smart Queues
    if redis_cmd("GET", "dc_q:migrated_v1"):
        return
    print("[QUEUE MIGRATION] Seeding dc_q:pending & dc_q:expiring from existing users...")
    all_raw = redis_hgetall("portal_users")
    for email, val in all_raw.items():
        user = json.loads(val) if isinstance(val, str) else val
        role = user.get("role")
        expires_at = int(user.get("expiresAt") or 0)
        if role == "pending_teacher":
            redis_cmd("SADD", "dc_q:pending", email)
        elif role == "teacher" and expires_at > 0:
            redis_cmd("ZADD", "dc_q:expiring", str(expires_at), email)
    redis_cmd("SET", "dc_q:migrated_v1", "1")
    print("[QUEUE MIGRATION] Done.")


def process_once(failed_teams):
    now = int(time.time() * 1000)

    # Smart Queues: Read ONLY pending & expired emails (never HGETALL 50k users!)
    pending_list = redis_cmd("SMEMBERS", "dc_q:pending") or []
    expired_list = redis_cmd("ZRANGEBYSCORE", "dc_q:expiring", "0", str(now)) or []

    expired_set = set(expired_list)
    candidate_emails = list(dict.fromkeys(list(pending_list) + list(expired_list)))

    if not candidate_emails:
        return 0, []

    raw_users = redis_cmd("HMGET", "portal_users", *candidate_emails) or []
    grouped = {}

    for email, val in zip(candidate_emails, raw_users):
        if not val:
            redis_cmd("SREM", "dc_q:pending", email)
            redis_cmd("ZREM", "dc_q:expiring", email)
            continue

        user = json.loads(val) if isinstance(val, str) else val
        role = user.get("role")
        expires_at = int(user.get("expiresAt") or 0)

        need_action = None
        if role == "pending_teacher":
            need_action = "DESIGNER"
        elif email in expired_set and expires_at > 0 and now >= expires_at:
            need_action = "MEMBER"
        else:
            # Clean up stale queue entry if status already changed
            if role != "pending_teacher":
                redis_cmd("SREM", "dc_q:pending", email)
            if email in expired_set and (expires_at == 0 or now < expires_at):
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
            msg = f"Cookie missing for {team_id}. Admin panel eken me account eke cookie eka danna."
            save_team_status(team_id, False, msg)
            team_errors.append(f"{team_id}: No cookie")
            failed_teams.add(team_id)
            continue

        session = requests.Session(impersonate="chrome")
        team_processed = 0

        try:
            for email, user, need_action in tasks:
                print(f"[{team_id}] Processing {email} -> {need_action}")
                canva_uid = user.get("canvaUserId")
                if not canva_uid:
                    canva_uid = find_member_id(session, cookie_str, email)
                    if not canva_uid:
                        user["lastError"] = "Canva team eke me email eka hoyaganna bari una. Mulinma Student widihata Join wenna."
                        if need_action == "DESIGNER":
                            user["role"] = "student"
                        redis_cmd("HSET", "portal_users", email, json.dumps(user))
                        redis_cmd("SREM", "dc_q:pending", email)
                        redis_cmd("ZREM", "dc_q:expiring", email)
                        print(f"[{team_id}] Member not found in Canva: {email}")
                        continue
                    user["canvaUserId"] = canva_uid

                update_member_role(session, cookie_str, canva_uid, need_action)

                if need_action == "DESIGNER":
                    new_expiry = now + HOURS_24_MS
                    user["role"] = "teacher"
                    user["activatedAt"] = now
                    user["expiresAt"] = new_expiry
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
                    redis_cmd("ZADD", "dc_q:expiring", str(new_expiry), email)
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

            save_team_status(team_id, True, f"Updated {team_processed} user(s) OK.")
        except Exception as e:
            err_msg = str(e)
            save_team_status(team_id, False, err_msg)
            team_errors.append(f"{team_id}: {err_msg}")
            failed_teams.add(team_id)
            continue

    return total_processed, team_errors


def main():
    if not REDIS_URL or not REDIS_TOKEN:
        raise RuntimeError("Missing KV_REST_API_URL or KV_REST_API_TOKEN")

    migrate_queues_once()

    total_processed = 0
    last_errors = []
    failed_teams = set()
    start = time.time()

    try:
        while True:
            elapsed = time.time() - start
            # Signal to Vercel that a warm worker is already alive (prevents duplicate GitHub boots)
            if (WARM_SECONDS - elapsed) > 15:
                redis_cmd("SET", "dc_worker_warm", "1", "EX", "25")
            else:
                redis_cmd("DEL", "dc_worker_warm")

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
            time.sleep(4)

        if last_errors:
            save_status(False, " | ".join(last_errors)[:400], total_processed)
        elif total_processed == 0:
            save_status(True, "Worker OK — No pending or expired users.", 0)
    except Exception as e:
        save_status(False, str(e), total_processed)
        raise
    finally:
        try:
            redis_cmd("DEL", "dc_worker_warm")
        except Exception:
            pass


if __name__ == "__main__":
    main()
