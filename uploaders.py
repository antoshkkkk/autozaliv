"""Загрузчики видео: YouTube, TikTok, Instagram. Только официальные API."""
import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
TOKENS_DIR = os.path.join(BASE, "tokens")
os.makedirs(TOKENS_DIR, exist_ok=True)


# ---------------------------------------------------------------- YouTube
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def youtube_credentials(account):
    """Возвращает OAuth-credentials; при первом запуске открывает браузер."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    token_path = os.path.join(TOKENS_DIR, f"youtube_{account['name']}.json")
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, YT_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if os.environ.get("AUTOPOSTER_HEADLESS"):
                raise RuntimeError(
                    f"YouTube «{account['name']}»: нет действующего токена. "
                    "Войдите на своём ПК (main.py → «Подключить аккаунты») "
                    "и скопируйте tokens/ на сервер")
            flow = InstalledAppFlow.from_client_secrets_file(
                account["client_secrets_file"], YT_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w") as f:
            f.write(creds.to_json())
    return creds


def upload_youtube(account, video_path, title, description, log):
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    yt = build("youtube", "v3", credentials=youtube_credentials(account))
    body = {
        "snippet": {"title": title[:100], "description": description,
                    "categoryId": account.get("category_id", "22")},
        "status": {"privacyStatus": account.get("privacy", "public"),
                   "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_path, chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            log(f"  YouTube: {int(status.progress() * 100)}%")
    return f"https://youtu.be/{resp['id']}"


# ---------------------------------------------------------------- TikTok
TT_API = "https://open.tiktokapis.com"


def _tt_token_path(account):
    return os.path.join(TOKENS_DIR, f"tiktok_{account['name']}.json")


def tiktok_connect(account, log=print):
    """OAuth с PKCE через localhost. В кабинете TikTok добавьте redirect URI
    http://localhost:8765/callback"""
    redirect = "http://localhost:8765/callback"
    verifier = secrets.token_urlsafe(64)[:100]
    challenge = hashlib.sha256(verifier.encode()).hexdigest()  # TikTok: hex, не base64
    state = secrets.token_urlsafe(16)
    result = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("Готово, окно можно закрыть.".encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("localhost", 8765), H)
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    url = "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode({
        "client_key": account["client_key"], "scope": "video.publish,video.upload",
        "response_type": "code", "redirect_uri": redirect, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    webbrowser.open(url)
    t.join(timeout=300)
    srv.server_close()
    if result.get("state") != state or "code" not in result:
        raise RuntimeError("TikTok: авторизация не завершена")
    r = requests.post(f"{TT_API}/v2/oauth/token/", data={
        "client_key": account["client_key"],
        "client_secret": account["client_secret"],
        "code": result["code"], "grant_type": "authorization_code",
        "redirect_uri": redirect, "code_verifier": verifier}, timeout=30)
    data = r.json()
    if "access_token" not in data:
        raise RuntimeError(f"TikTok token error: {data}")
    data["obtained_at"] = time.time()
    with open(_tt_token_path(account), "w") as f:
        json.dump(data, f)
    log("TikTok: аккаунт подключён")


def _tiktok_access_token(account):
    path = _tt_token_path(account)
    if not os.path.exists(path):
        raise RuntimeError("TikTok не подключён: нажмите «Подключить аккаунты»")
    with open(path) as f:
        tok = json.load(f)
    if time.time() > tok["obtained_at"] + tok.get("expires_in", 86400) - 300:
        r = requests.post(f"{TT_API}/v2/oauth/token/", data={
            "client_key": account["client_key"],
            "client_secret": account["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"]}, timeout=30)
        new = r.json()
        if "access_token" not in new:
            raise RuntimeError(f"TikTok refresh error: {new}")
        new["obtained_at"] = time.time()
        tok = new
        with open(path, "w") as f:
            json.dump(tok, f)
    return tok["access_token"]


def upload_tiktok(account, video_path, title, description, log):
    token = _tiktok_access_token(account)
    size = os.path.getsize(video_path)
    chunk = size if size <= 64 * 1024 * 1024 else 32 * 1024 * 1024
    total = max(1, size // chunk)  # последний чанк забирает остаток
    # Непроверенные приложения TikTok могут публиковать только SELF_ONLY.
    init = requests.post(
        f"{TT_API}/v2/post/publish/video/init/",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json; charset=UTF-8"},
        json={"post_info": {"title": (title + " " + description).strip()[:2200],
                            "privacy_level": account.get("privacy", "SELF_ONLY")},
              "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                              "chunk_size": chunk, "total_chunk_count": total}},
        timeout=60).json()
    if init.get("error", {}).get("code") != "ok":
        raise RuntimeError(f"TikTok init: {init}")
    upload_url = init["data"]["upload_url"]
    publish_id = init["data"]["publish_id"]
    with open(video_path, "rb") as f:
        for i in range(total):
            start = i * chunk
            data = f.read(chunk if i < total - 1 else size - start)
            end = start + len(data) - 1
            r = requests.put(upload_url, data=data, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(data)),
                "Content-Range": f"bytes {start}-{end}/{size}"}, timeout=600)
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"TikTok upload {r.status_code}: {r.text}")
            log(f"  TikTok: чанк {i + 1}/{total}")
    for _ in range(60):
        st = requests.post(
            f"{TT_API}/v2/post/publish/status/fetch/",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            json={"publish_id": publish_id}, timeout=30).json()
        s = st.get("data", {}).get("status")
        if s == "PUBLISH_COMPLETE":
            return f"publish_id={publish_id}"
        if s == "FAILED":
            raise RuntimeError(f"TikTok: {st['data'].get('fail_reason')}")
        time.sleep(5)
    raise RuntimeError("TikTok: таймаут ожидания публикации")


# ---------------------------------------------------------------- Instagram
IG_API = "https://graph.facebook.com/v21.0"


def upload_instagram(account, video_path, title, description, log):
    """Reels через resumable upload. Нужны ig_user_id и долгоживущий access_token."""
    uid, token = account["ig_user_id"], account["access_token"]
    caption = (title + "\n\n" + description).strip()[:2200]
    size = os.path.getsize(video_path)
    r = requests.post(f"{IG_API}/{uid}/media", data={
        "media_type": "REELS", "upload_type": "resumable",
        "caption": caption, "access_token": token}, timeout=60).json()
    if "id" not in r:
        raise RuntimeError(f"Instagram container: {r}")
    cid = r["id"]
    with open(video_path, "rb") as f:
        up = requests.post(f"https://rupload.facebook.com/ig-api-upload/v21.0/{cid}",
                           headers={"Authorization": f"OAuth {token}",
                                    "offset": "0", "file_size": str(size)},
                           data=f, timeout=1800).json()
    if not up.get("success"):
        raise RuntimeError(f"Instagram upload: {up}")
    for _ in range(60):
        st = requests.get(f"{IG_API}/{cid}", params={
            "fields": "status_code,status", "access_token": token}, timeout=30).json()
        code = st.get("status_code")
        log(f"  Instagram: {code}")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram: {st}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram: таймаут обработки видео")
    pub = requests.post(f"{IG_API}/{uid}/media_publish", data={
        "creation_id": cid, "access_token": token}, timeout=60).json()
    if "id" not in pub:
        raise RuntimeError(f"Instagram publish: {pub}")
    return f"media_id={pub['id']}"


UPLOADERS = {"youtube": upload_youtube, "tiktok": upload_tiktok,
             "instagram": upload_instagram}
