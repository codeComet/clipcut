"""Each user's connected social accounts and personal settings (alerts, posting pause).

Stored under users/<user>/accounts. People connect YouTube, Instagram and TikTok with one click: they sign in on the
platform's own page and come back. For that, whoever runs the server registers one app with each platform once
(its id and secret), in .env or in the dashboard (Settings, Connected apps, Set up). Those belong to the server,
never to users."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import config, ctx

_lock = threading.RLock()
_states: dict = {}   # one-time values for the connect redirects: state -> (user id, when, platform)

SECRET_KEYS = ("discord_webhook", "telegram_token")
SETTING_DEFAULTS = {"discord_webhook": "", "telegram_token": "", "telegram_chat": "", "paused": False,
                    "digest_hour": 8, "last_digest": "", "tour_done": False}

YT_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
IG = "https://graph.instagram.com"
IG_UPLOAD = "https://rupload.facebook.com/ig-api-upload/v21.0"
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish"
# Meta's Facebook Login for Business: Instagram accounts linked to a Facebook Page, reached through graph.facebook.com.
# The permissions come from the login configuration, whose id is saved with the app: Login for Business needs one.
FB = "https://graph.facebook.com/v21.0"
TT = "https://open.tiktokapis.com/v2"
TT_SCOPES = "user.info.basic,video.publish,video.upload"   # video.upload: drafts in the TikTok inbox
PLATFORM_NAMES = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}


def _dir() -> Path:
    d = config.user_dir(ctx.uid()) / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name, default):
    f = _dir() / name
    if not f.exists():
        return default
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return default


def _write(name, data):
    with _lock:
        d = _dir()
        tmp = d / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            tmp.chmod(0o600)                 # these hold posting tokens: readable by the app only
        except OSError:
            pass
        tmp.replace(d / name)
        if name == "settings.json":
            _settings_mem[ctx.uid()] = {**SETTING_DEFAULTS, **data}
    ctx.bump()


# ------------------------------------------------------------------ the server's apps with each platform
# name -> (what the platform calls the id, what it calls the secret, .env names for both)
APPS = {"google": ("Client ID", "Client secret", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "instagram": ("Meta app ID", "Meta app secret", "CLIPCUT_IG_APP_ID", "CLIPCUT_IG_APP_SECRET"),
        "tiktok": ("Client key", "Client secret", "CLIPCUT_TIKTOK_CLIENT_KEY", "CLIPCUT_TIKTOK_CLIENT_SECRET")}
APP_FOR = {"youtube": "google", "instagram": "instagram", "tiktok": "tiktok"}
_apps_seen = {"at": None, "data": {}}


def _apps_file() -> Path:
    return config.DATA_DIR / "apps.json"


def _apps_saved() -> dict:
    f = _apps_file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    if _apps_seen["at"] != at:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if at else {}
        except (OSError, ValueError):
            data = {}
        _apps_seen.update(at=at, data=data if isinstance(data, dict) else {})
    return _apps_seen["data"]


def app_keys(name: str) -> tuple:
    """(id, secret) of the server's app with this platform: what the dashboard saved, or else .env."""
    saved = _apps_saved().get(name) or {}
    if saved.get("id") and saved.get("secret"):
        return saved["id"], saved["secret"]
    if name == "google":
        return config.google_client()
    _l1, _l2, id_env, secret_env = APPS[name]
    return (config.env(id_env) or "").strip(), (config.env(secret_env) or "").strip()


def ig_config_id() -> str:
    """The Facebook Login for Business configuration id: saved from the dashboard, or else .env."""
    return str((_apps_saved().get("instagram") or {}).get("config") or config.env("CLIPCUT_IG_CONFIG_ID") or "").strip()


def can_connect(platform: str) -> bool:
    return all(app_keys(APP_FOR[platform])) and (platform != "instagram" or bool(ig_config_id()))


def redirect_for(platform: str) -> str:
    return f"{config.PUBLIC_URL}/oauth/{platform}/callback"


def apps_public() -> dict:
    """For the setup panel: whether each app is set, never its secret."""
    out = {}
    for platform, name in APP_FOR.items():
        cid, secret = app_keys(name)
        out[platform] = {"ready": can_connect(platform), "id_label": APPS[name][0], "secret_label": APPS[name][1],
                         "id_hint": cid[:6] + "…" if len(cid) > 10 else cid, "redirect": redirect_for(platform),
                         "https": config.PUBLIC_URL.startswith("https://"),
                         "from_dashboard": bool((_apps_saved().get(name) or {}).get("id"))}
    out["instagram"]["config_id"] = ig_config_id()          # not a secret: it is in every Connect link
    return out


def save_app(platform: str, cid: str, secret: str, config_id: str = "") -> dict:
    """Save the server's app for a platform, from the dashboard. An empty secret keeps the saved one."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    name = APP_FOR[platform]
    cid, secret = str(cid or "").strip()[:200], str(secret or "").strip()[:300]
    old = _apps_saved().get(name) or {}
    config_id = str(config_id or "").strip()
    if config_id and not re.fullmatch(r"\d{5,30}", config_id):
        raise ValueError("Paste the configuration ID exactly as Meta shows it (only digits).")
    if not cid and not secret and not (config_id and old.get("id")):
        raise ValueError(f"Paste the {APPS[name][0]} and {APPS[name][1]}.")
    cid = cid or old.get("id", "")                # only a new secret typed: keep the saved id
    if not re.fullmatch(r"[\w.\-]{4,200}", cid):
        raise ValueError(f"Paste the {APPS[name][0]} exactly as the platform shows it.")
    secret = secret or (old.get("secret") if old.get("id") == cid else "")
    if not secret:
        raise ValueError(f"Paste the {APPS[name][1]} too.")
    if name == "instagram" and not (config_id or old.get("config") or config.env("CLIPCUT_IG_CONFIG_ID")):
        raise ValueError("Paste the configuration ID too (Facebook Login for Business, Configurations).")
    with _lock:
        data = dict(_apps_saved())
        data[name] = {"id": cid, "secret": secret}
        if name == "instagram" and (config_id or old.get("config")):
            data[name]["config"] = config_id or old["config"]
        tmp = _apps_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(_apps_file())
        _apps_seen["at"] = None
    return apps_public()


def _new_state(platform: str) -> str:
    state = secrets.token_urlsafe(16)
    for k in [k for k, v in list(_states.items()) if time.time() - v[1] > 900]:
        _states.pop(k, None)
    _states[state] = (ctx.uid(), time.time(), platform)
    return state


def _take_state(state: str, platform: str):
    got = _states.pop(state or "", None)
    if not got or got[0] != ctx.uid() or got[2] != platform or time.time() - got[1] > 900:
        raise ValueError("This sign-in has expired. Press Connect again.")


def connect_url(platform: str) -> str:
    """Where the Connect button sends the browser: the platform's own sign-in page."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    if not can_connect(platform):
        raise ValueError(f"Connecting {PLATFORM_NAMES[platform]} isn't set up on this server yet.")
    cid, _ = app_keys(APP_FOR[platform])
    state, redirect = _new_state(platform), redirect_for(platform)
    if platform == "youtube":
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": YT_SCOPES,
            "access_type": "offline", "prompt": "consent", "state": state})
    if platform == "instagram":
        return "https://www.facebook.com/v21.0/dialog/oauth?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code", "state": state,
            "config_id": ig_config_id(), "override_default_response_type": "true"})
    return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({
        "client_key": cid, "redirect_uri": redirect, "response_type": "code", "scope": TT_SCOPES, "state": state})


def connect_finish(platform: str, code: str, state: str) -> dict:
    _take_state(state, platform)
    code = (code or "").split("#")[0]           # Instagram adds "#_" to the code
    if not code:
        raise ValueError("The platform did not send a sign-in code. Try again.")
    return {"youtube": _youtube_finish, "instagram": _instagram_finish, "tiktok": _tiktok_finish}[platform](code)


# ------------------------------------------------------------------ links the platforms can fetch a clip from
# Instagram takes a video by address, not as an upload. Each address works for one clip, for one hour, and is
# signed, so it cannot be guessed or changed to reach anything else.
def _link_key() -> bytes:
    f = config.DATA_DIR / "link.key"
    if not f.exists():
        with _lock:
            if not f.exists():
                f.write_bytes(secrets.token_bytes(32))
                try:
                    f.chmod(0o600)
                except OSError:
                    pass
    return f.read_bytes()


def clip_link(job_id: str, file_name: str, seconds: int = 3600) -> str:
    body = json.dumps([ctx.uid(), job_id, file_name, int(time.time() + seconds)], separators=(",", ":")).encode()
    b = base64.urlsafe_b64encode(body).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
    return f"{config.PUBLIC_URL}/pub/{b}.{sig}.mp4"


def read_clip_link(token: str):
    """(user id, job id, file name) for a valid, unexpired link, else None."""
    try:
        b, sig = token.split(".")
        want = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        if not hmac.compare_digest(sig, want):
            return None
        uid, job_id, name, until = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
        if time.time() > until or not re.fullmatch(r"[\w\-]+\.mp4", name):
            return None
        return uid, job_id, name
    except (ValueError, TypeError):
        return None


# ------------------------------------------------------------------ settings
_settings_mem: dict = {}


def settings() -> dict:
    u = ctx.uid()
    if u not in _settings_mem:
        _settings_mem[u] = {**SETTING_DEFAULTS, **_read("settings.json", {})}
    return dict(_settings_mem[u])


def save_settings(patch: dict) -> dict:
    with _lock:
        s = settings()
        for k, v in patch.items():
            if k not in SETTING_DEFAULTS:
                continue
            if k in ("paused", "tour_done"):
                v = bool(v)
            elif k == "digest_hour":
                v = max(0, min(23, int(v)))
            else:
                v = str(v).strip()[:300]
                if k == "discord_webhook" and v and not v.startswith("https://discord.com/api/webhooks/"):
                    raise ValueError("That doesn't look like a Discord webhook link.")
                if k in SECRET_KEYS and v == "":
                    continue  # blank means "keep what is saved"
            s[k] = v
        _write("settings.json", s)
        return s


def public_settings() -> dict:
    s = settings()
    return {k: (bool(v) if k in SECRET_KEYS else v) for k, v in s.items()}


# ------------------------------------------------------------------ accounts
def _all() -> list:
    return [a for a in _read("accounts.json", []) if a.get("platform") in PLATFORM_NAMES]


def get(aid):
    return next((a for a in _all() if a["id"] == aid), None)


def list_accounts() -> list:
    return [{"id": a["id"], "platform": a["platform"], "label": PLATFORM_NAMES[a["platform"]], "name": a["name"],
             "handle": a["name"], "added": a["added"], "detail": a.get("detail", "")} for a in _all()]


def _put(acc):
    with _lock:
        rest = [a for a in _all() if a["id"] != acc["id"]]
        _write("accounts.json", rest + [acc])


def remove(aid):
    with _lock:
        _write("accounts.json", [a for a in _all() if a["id"] != aid])


def _check(r, what):
    if r.status_code >= 400:
        raise RuntimeError(f"{what} failed ({r.status_code}): {r.text[:300]}")
    return r


# ------------------------------------------------------------------ YouTube
def youtube_ready() -> bool:
    return can_connect("youtube")


def _youtube_finish(code: str) -> dict:
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect_for("youtube"), "grant_type": "authorization_code"}, timeout=30), "Google sign-in").json()
    if "refresh_token" not in tok:
        raise ValueError("Google did not return a long-lived sign-in. Remove ClipCut's access in your Google account and connect again.")
    ch = _check(httpx.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                          headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30), "Reading the channel").json()
    if not ch.get("items"):
        raise ValueError("That Google account has no YouTube channel. Create one on YouTube, then connect again.")
    item = ch["items"][0]
    acc = {"id": f"yt_{item['id']}", "platform": "youtube", "name": item["snippet"]["title"], "added": time.time(),
           "refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
           "expires": time.time() + tok.get("expires_in", 3600) - 60}
    _put(acc)
    return acc


def _yt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": secret,
        "refresh_token": acc["refresh_token"], "grant_type": "refresh_token"}, timeout=30),
        "Refreshing the YouTube sign-in").json()
    acc.update(access_token=tok["access_token"], expires=time.time() + tok.get("expires_in", 3600) - 60)
    _put(acc)
    return acc["access_token"]


def youtube_upload(acc, path: Path, title: str, description: str, tags: list, privacy: str):
    token = _yt_token(acc)
    meta = {"snippet": {"title": re.sub(r"[<>]", "", title)[:100] or "Clip", "description": re.sub(r"[<>]", "", description)[:4900],
                        "tags": tags[:15], "categoryId": "20"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    size = path.stat().st_size
    start = _check(httpx.post("https://www.googleapis.com/upload/youtube/v3/videos",
                              params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
                              headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                                       "X-Upload-Content-Length": str(size)}, timeout=60), "Starting the YouTube upload")
    with path.open("rb") as f:
        done = _check(httpx.put(start.headers["Location"], content=f.read(),
                                headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"}, timeout=900),
                      "Uploading to YouTube").json()
    return done["id"], f"https://www.youtube.com/shorts/{done['id']}"


def youtube_stats(acc, ids: list) -> dict:
    """video id -> views, likes, comments. YouTube does not say how often a video was shared."""
    out = {}
    for i in range(0, len(ids), 50):
        r = _check(httpx.get("https://www.googleapis.com/youtube/v3/videos",
                             params={"part": "statistics", "id": ",".join(ids[i:i + 50])},
                             headers={"Authorization": f"Bearer {_yt_token(acc)}"}, timeout=30), "Reading YouTube views").json()
        for it in r.get("items", []):
            st = it["statistics"]
            out[it["id"]] = {"views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                             "comments": int(st.get("commentCount", 0))}
    return out


# ------------------------------------------------------------------ Instagram (Facebook Login for Business)
def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _instagram_finish(code: str) -> dict:
    cid, secret = app_keys("instagram")
    token = _check(httpx.get(f"{FB}/oauth/access_token", params={
        "client_id": cid, "client_secret": secret, "redirect_uri": redirect_for("instagram"), "code": code},
        timeout=30), "Instagram sign-in").json()["access_token"]
    try:  # a person's token lasts an hour unless swapped for a 60-day one; a system user's never expires: kept as is
        token = _check(httpx.get(f"{FB}/oauth/access_token", params={
            "grant_type": "fb_exchange_token", "client_id": cid, "client_secret": secret, "fb_exchange_token": token},
            timeout=30), "Keeping the Instagram sign-in").json()["access_token"]
    except Exception:  # noqa: BLE001
        pass
    found = {}                                           # Instagram account id -> the token to post with
    try:  # through the Facebook Pages it was given; a Page's own token does not expire
        pages = _check(httpx.get(f"{FB}/me/accounts", params={
            "fields": "access_token,instagram_business_account", "limit": 100},
            headers=_bearer(token), timeout=30), "Reading your Facebook Pages").json().get("data") or []
        for pg in pages:
            ig = pg.get("instagram_business_account") or {}
            if ig.get("id"):
                found[str(ig["id"])] = pg.get("access_token") or token
    except Exception:  # noqa: BLE001 - some tokens cannot list Pages; the granted accounts are read below instead
        pass
    if not found:  # the Instagram accounts this sign-in was granted directly
        data = _check(httpx.get(f"{FB}/debug_token", params={"input_token": token, "access_token": f"{cid}|{secret}"},
                                timeout=30), "Reading the Instagram sign-in").json().get("data") or {}
        if "instagram_content_publish" not in (data.get("scopes") or ["instagram_content_publish"]):
            raise ValueError("ClipCut needs permission to publish. Connect again and leave every box ticked.")
        for sc in data.get("granular_scopes") or []:
            if sc.get("scope") in ("instagram_basic", "instagram_content_publish"):
                for t in sc.get("target_ids") or []:
                    found.setdefault(str(t), token)
    if not found:
        raise ValueError("No Instagram account came with that sign-in. It must be a Business or Creator account linked "
                         "to a Facebook Page, and chosen when you connect.")
    return [_instagram_save_fb(ig_id, tok) for ig_id, tok in found.items()][0]


def _instagram_save_fb(ig_id: str, token: str) -> dict:
    me = _check(httpx.get(f"{FB}/{ig_id}", params={"fields": "username"}, headers=_bearer(token), timeout=30),
                "Reading the Instagram account").json()
    acc = {"id": f"ig_{ig_id}", "platform": "instagram", "name": "@" + me["username"], "added": time.time(),
           "user_id": ig_id, "token": token, "token_time": time.time(), "api": FB, "detail": "Through Facebook"}
    _put(acc)
    return acc


def _instagram_save(token: str) -> dict:
    me = _check(httpx.get(f"{IG}/me", params={"fields": "user_id,username,account_type"},
                          headers={"Authorization": f"Bearer {token}"}, timeout=30), "Reading the Instagram account").json()
    kind = str(me.get("account_type") or "")
    acc = {"id": f"ig_{me['user_id']}", "platform": "instagram", "name": "@" + me["username"], "added": time.time(),
           "user_id": str(me["user_id"]), "token": token, "token_time": time.time(),
           "detail": {"BUSINESS": "Business account", "MEDIA_CREATOR": "Creator account"}.get(kind.upper(), "")}
    _put(acc)
    return acc


def instagram_add(token: str) -> dict:
    """An account added with a token pasted from the Meta app dashboard (older way; Connect is the normal one)."""
    return _instagram_save(token.strip())


def _ig_token(acc) -> str:
    if acc.get("api") == FB:          # Facebook tokens are not refreshed this way (a Page's token does not expire)
        return acc["token"]
    if time.time() - acc.get("token_time", 0) > 7 * 86400:  # tokens last 60 days; refresh weekly
        try:
            r = _check(httpx.get(f"{IG}/refresh_access_token", params={"grant_type": "ig_refresh_token"},
                                 headers={"Authorization": f"Bearer {acc['token']}"}, timeout=30), "Refreshing").json()
            acc.update(token=r["access_token"], token_time=time.time())
            _put(acc)
        except Exception:  # noqa: BLE001 - keep using the current token until it truly expires
            pass
    return acc["token"]


def instagram_upload(acc, path: Path, caption: str, job_id: str = ""):
    """A Reel. On a public site Instagram fetches the clip from a one-hour signed link; on a computer it cannot
    reach, the file is sent instead (only possible for some app types)."""
    token = _ig_token(acc)
    auth = {"Authorization": f"Bearer {token}"}
    uid, api = acc["user_id"], acc.get("api") or IG
    if config.PUBLIC_URL.startswith("https://") and job_id:
        box = _check(httpx.post(f"{api}/{uid}/media", data={"media_type": "REELS", "video_url": clip_link(job_id, path.name),
                                                           "caption": caption[:2200], "share_to_feed": "true"},
                                headers=auth, timeout=60), "Starting the Instagram post").json()
    else:
        box = _check(httpx.post(f"{api}/{uid}/media", data={"media_type": "REELS", "upload_type": "resumable",
                                                           "caption": caption[:2200], "share_to_feed": "true"},
                                headers=auth, timeout=60), "Starting the Instagram upload").json()
        with path.open("rb") as f:
            _check(httpx.post(f"{IG_UPLOAD}/{box['id']}", content=f.read(),
                              headers={"Authorization": f"OAuth {token}", "offset": "0",
                                       "file_size": str(path.stat().st_size)}, timeout=900),
                   "Uploading to Instagram (posting from a computer needs a public https address)")
    for _ in range(90):
        st = _check(httpx.get(f"{api}/{box['id']}", params={"fields": "status_code,status"}, headers=auth, timeout=30),
                    "Checking the Instagram upload").json()
        if st.get("status_code") in ("FINISHED", "PUBLISHED"):
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram rejected the video: {st.get('status', st['status_code'])}")
        time.sleep(6)
    else:
        raise RuntimeError("Instagram took too long to process the video.")
    pub = _check(httpx.post(f"{api}/{uid}/media_publish", data={"creation_id": box["id"]}, headers=auth, timeout=60),
                 "Publishing on Instagram").json()
    link = ""
    try:
        link = httpx.get(f"{api}/{pub['id']}", params={"fields": "permalink"}, headers=auth, timeout=30).json().get("permalink", "")
    except Exception:  # noqa: BLE001
        pass
    return pub["id"], link


def instagram_stats(acc, media_id: str) -> dict:
    """views, likes, comments, shares of one post; {} when Instagram will not say."""
    api = acc.get("api") or IG
    r = httpx.get(f"{api}/{media_id}/insights", params={"metric": "views,likes,comments,shares"},
                  headers={"Authorization": f"Bearer {_ig_token(acc)}"}, timeout=30)
    if r.status_code != 200:
        return {}
    return {d["name"]: int(d["values"][0]["value"]) for d in r.json().get("data", []) if d.get("values")}


# ------------------------------------------------------------------ TikTok (Login Kit + Content Posting API)
def _tt(r, what):
    """TikTok answers with an "error" object even on success; anything but "ok" is a failure."""
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    if r.status_code >= 400 or (err and err.get("code") not in (None, "ok")) or (isinstance(data.get("error"), str)):
        code = err.get("code") or data.get("error") or r.status_code
        msg = err.get("message") or data.get("error_description") or r.text[:200]
        e = RuntimeError(f"{what} failed ({code}): {msg}")
        e.code = code
        raise e
    return data


def _tt_tokens(form: dict) -> dict:
    cid, secret = app_keys("tiktok")
    return _tt(httpx.post(f"{TT}/oauth/token/", data={"client_key": cid, "client_secret": secret, **form},
                          headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30), "TikTok sign-in")


def _tiktok_finish(code: str) -> dict:
    tok = _tt_tokens({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_for("tiktok")})
    scope = str(tok.get("scope", ""))
    if "video.publish" not in scope and "video.upload" not in scope:
        raise ValueError("ClipCut needs permission to post videos. Connect again and allow posting.")
    acc = {"id": f"tt_{tok['open_id']}", "platform": "tiktok", "name": "TikTok account", "added": time.time(),
           "open_id": tok["open_id"], "scope": scope, "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
           "expires": time.time() + int(tok.get("expires_in", 7200)) - 120}
    try:
        info = _tiktok_creator(acc)
        acc["name"] = "@" + info["creator_username"] if info.get("creator_username") else info.get("creator_nickname") or acc["name"]
    except Exception:  # noqa: BLE001 - the name is only for showing
        pass
    _put(acc)
    return acc


def _tt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    tok = _tt_tokens({"grant_type": "refresh_token", "refresh_token": acc["refresh_token"]})
    # every refresh hands out a new refresh token and retires the old one: keep the new one straight away
    acc.update(access_token=tok["access_token"], refresh_token=tok.get("refresh_token", acc["refresh_token"]),
               expires=time.time() + int(tok.get("expires_in", 7200)) - 120)
    _put(acc)
    return acc["access_token"]


def _tt_post(acc, path_, body, what):
    return _tt(httpx.post(f"{TT}{path_}", json=body, timeout=60,
                          headers={"Authorization": f"Bearer {_tt_token(acc)}", "Content-Type": "application/json; charset=UTF-8"}),
               what).get("data") or {}


def _tiktok_creator(acc) -> dict:
    return _tt_post(acc, "/post/publish/creator_info/query/", {}, "Reading the TikTok account")


# ClipCut's visibility setting -> what TikTok calls it, best first
TT_PRIVACY = {"public": ["PUBLIC_TO_EVERYONE", "FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS"],
              "unlisted": ["MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"], "private": ["SELF_ONLY"]}


def _tt_chunks(size: int) -> tuple:
    """(chunk size, how many). Up to 64 MB goes in one piece; bigger files in 10 MB pieces, the last one taking the rest."""
    if size <= 64_000_000:
        return size, 1
    return 10_000_000, size // 10_000_000


def _tt_send(box: dict, path: Path, chunk: int, count: int):
    """Upload the file to the address TikTok handed out, in the pieces it was told about."""
    size = path.stat().st_size
    with path.open("rb") as f:
        for n in range(count):
            first = n * chunk
            last = size - 1 if n == count - 1 else first + chunk - 1
            part = f.read(last - first + 1)
            r = httpx.put(box["upload_url"], content=part, timeout=900, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(part)), "Content-Range": f"bytes {first}-{last}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"Uploading to TikTok failed ({r.status_code}): {r.text[:200]}")


def _tt_wait(acc, publish_id: str, done: tuple) -> dict:
    for _ in range(120):
        st = _tt_post(acc, "/post/publish/status/fetch/", {"publish_id": publish_id}, "Checking the TikTok post")
        if st.get("status") in done:
            return st
        if st.get("status") == "FAILED":
            raise RuntimeError(f"TikTok did not publish the video: {st.get('fail_reason') or 'no reason given'}")
        time.sleep(5)
    raise RuntimeError("TikTok took too long to publish the video.")


def tiktok_inbox(acc, path: Path):
    """Send the clip to the account's TikTok inbox as a draft: the owner taps Post in the app (and adds the caption,
    which this route cannot carry). Works before TikTok has audited the app for direct posting."""
    size = path.stat().st_size
    chunk, count = _tt_chunks(size)
    box = _tt_post(acc, "/post/publish/inbox/video/init/", {
        "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}},
        "Sending the clip to the TikTok inbox")
    _tt_send(box, path, chunk, count)
    _tt_wait(acc, box["publish_id"], ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"))
    if acc.get("detail") != TT_INBOX_NOTE:
        acc["detail"] = TT_INBOX_NOTE
        _put(acc)
    return box["publish_id"], ""


TT_INBOX_NOTE = "Clips arrive in your TikTok inbox as drafts: open TikTok, tap the notification and post (paste the caption)"


def tiktok_info(acc) -> dict:
    """What TikTok's posting rules say the post page must show and offer, read fresh from TikTok."""
    i = _tiktok_creator(acc)
    return {"nickname": i.get("creator_nickname") or "", "username": i.get("creator_username") or "",
            "avatar": i.get("creator_avatar_url") or "", "privacy_options": i.get("privacy_level_options") or [],
            "comment_disabled": bool(i.get("comment_disabled")), "duet_disabled": bool(i.get("duet_disabled")),
            "stitch_disabled": bool(i.get("stitch_disabled")), "max_seconds": i.get("max_video_post_duration_sec")}


TT_LEVELS = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")


def tiktok_choice(raw) -> dict:
    """The choices made on the TikTok post page, checked. TikTok's rules: the person picks who can watch (no default),
    turns comments, duets and stitches on themselves, and says whether it is promotional or a paid partnership."""
    if not isinstance(raw, dict):
        raise ValueError("Choose the TikTok settings first.")
    level = str(raw.get("privacy_level") or "")
    if level not in TT_LEVELS:
        raise ValueError("Choose who can watch the TikTok post.")
    out = {"title": str(raw.get("title") or "")[:2200], "privacy_level": level,
           **{k: raw.get(k) is True for k in ("allow_comment", "allow_duet", "allow_stitch", "brand_organic", "brand_content")}}
    if raw.get("disclose") is True and not (out["brand_organic"] or out["brand_content"]):
        raise ValueError("You said the post promotes a brand: tick Your brand, Branded content, or both.")
    if out["brand_content"] and level == "SELF_ONLY":
        raise ValueError("Branded content can't be private on TikTok. Choose who can watch again.")
    return out


def tiktok_upload(acc, path: Path, caption: str, privacy: str = "public", tt: dict | None = None):
    """With `tt` (chosen on the TikTok post page) it posts straight to the profile. Without it (automatic posts,
    scripts), TikTok's rules leave no one to make those choices, so the clip goes to the TikTok inbox as a draft."""
    if tt is None and "video.upload" in acc.get("scope", ""):
        return tiktok_inbox(acc, path)
    info = _tiktok_creator(acc)
    options = info.get("privacy_level_options") or ["SELF_ONLY"]
    level = next((p for p in TT_PRIVACY.get(privacy, ["SELF_ONLY"]) if p in options), "SELF_ONLY" if "SELF_ONLY" in options else options[0])
    size = path.stat().st_size
    chunk, count = _tt_chunks(size)

    if tt:
        if tt["privacy_level"] not in options:
            raise RuntimeError("That TikTok account no longer offers the chosen 'who can watch'. Post it again.")
        level = tt["privacy_level"]

    def init(lv):
        chosen = {"title": tt["title"], "disable_comment": not tt["allow_comment"], "disable_duet": not tt["allow_duet"],
                  "disable_stitch": not tt["allow_stitch"], "brand_organic_toggle": tt["brand_organic"],
                  "brand_content_toggle": tt["brand_content"]} if tt else {
                  "title": caption[:2200], "disable_duet": False, "disable_comment": False, "disable_stitch": False}
        return _tt_post(acc, "/post/publish/video/init/", {
            "post_info": {**chosen, "privacy_level": lv, "video_cover_timestamp_ms": 1000},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}},
            "Starting the TikTok post")
    note = ""
    try:
        box = init(level)
    except RuntimeError as e:
        if "unaudited" not in str(getattr(e, "code", "")):
            raise
        # TikTok has not audited this server's app for direct posting: such apps may only post to private accounts.
        # With the inbox permission, the clip goes to the TikTok inbox as a draft instead (public once posted there).
        if "video.upload" in acc.get("scope", ""):
            return tiktok_inbox(acc, path)
        if tt or level == "SELF_ONLY" or "SELF_ONLY" not in options:
            raise RuntimeError("TikTok only lets this server's app post to private accounts until TikTok audits it. "
                               "Add video.upload to the app in TikTok for Developers and connect TikTok again: "
                               "clips then arrive in your TikTok inbox as drafts.") from e
        level, note = "SELF_ONLY", "Posted as private: this server's TikTok app hasn't passed TikTok's review yet."
        box = init(level)
    _tt_send(box, path, chunk, count)
    st = _tt_wait(acc, box["publish_id"], ("PUBLISH_COMPLETE",))
    ids = st.get("publicaly_available_post_id") or st.get("publicly_available_post_id") or []
    user = info.get("creator_username") or ""
    url = f"https://www.tiktok.com/@{user}/video/{ids[0]}" if ids and user else ""
    if note:
        acc["detail"] = "Posts are private until this server's TikTok app is reviewed"
        _put(acc)
    return str(ids[0]) if ids else box["publish_id"], url
