"""
Facebook Page + Instagram Business publishing via the Meta Graph API.

Requires META_APP_ID / META_APP_SECRET config vars (a "Web application"-
equivalent Meta app, Business-verified, with pages_manage_posts and
instagram_content_publish granted through App Review — see the Phase 2
notes in the project plan). None of this can be exercised end-to-end until
that approval lands; until then routes/social.py's /social/accounts/connect
will fail with a clear "not configured" error rather than a confusing one.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests

GRAPH_API_VERSION = "v21.0"
GRAPH_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

APP_ID = os.environ.get("META_APP_ID")
CONFIG_ID = os.environ.get("META_CONFIG_ID")
APP_SECRET = os.environ.get("META_APP_SECRET")

SCOPES = ["pages_show_list", "pages_manage_posts", "pages_read_engagement", "instagram_basic", "instagram_content_publish"]


def is_configured() -> bool:
    return bool(APP_ID and APP_SECRET)


def build_oauth_url(redirect_uri: str, state: str) -> str:
    if not is_configured():
        raise RuntimeError("META_APP_ID/META_APP_SECRET are not set — Meta app isn't provisioned yet.")
    params = {
        "client_id": APP_ID,
        "redirect_uri": redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if CONFIG_ID:
        # Facebook Login for Business: permissions and Page/Instagram asset
        # selection come from the saved Configuration, not a scope list.
        params["config_id"] = CONFIG_ID
        params["override_default_response_type"] = "true"
    else:
        params["scope"] = ",".join(SCOPES)
    query = "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
    return f"https://www.facebook.com/{GRAPH_API_VERSION}/dialog/oauth?{query}"


def exchange_code_for_user_token(code: str, redirect_uri: str) -> str:
    resp = requests.get(f"{GRAPH_URL}/oauth/access_token", params={
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "redirect_uri": redirect_uri,
        "code": code,
    })
    resp.raise_for_status()
    return resp.json()["access_token"]


def get_long_lived_user_token(short_lived_token: str) -> tuple:
    """Returns (token, expires_at). Long-lived user tokens last ~60 days."""
    resp = requests.get(f"{GRAPH_URL}/oauth/access_token", params={
        "grant_type": "fb_exchange_token",
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "fb_exchange_token": short_lived_token,
    })
    resp.raise_for_status()
    data = resp.json()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=data.get("expires_in", 5184000))
    return data["access_token"], expires_at


def list_pages(user_token: str) -> list:
    """Pages this user can manage — used to let them pick which Page/IG
    account to connect after the OAuth dialog."""
    resp = requests.get(f"{GRAPH_URL}/me/accounts", params={"access_token": user_token})
    resp.raise_for_status()
    return resp.json().get("data", [])


def granted_page_ids(user_token: str) -> list:
    """Page ids the user ticked in the login dialog, from the token's granular
    scopes. Used as a fallback when /me/accounts comes back empty."""
    resp = requests.get(f"{GRAPH_URL}/debug_token", params={
        "input_token": user_token, "access_token": f"{APP_ID}|{APP_SECRET}",
    })
    resp.raise_for_status()
    ids = []
    for scope in resp.json().get("data", {}).get("granular_scopes", []):
        if scope.get("scope") in ("pages_show_list", "pages_manage_posts"):
            ids.extend(scope.get("target_ids", []))
    return list(dict.fromkeys(ids))


def diagnose_login(user_token: str) -> str:
    """Compact raw view of what Facebook knows about this login — for debugging
    an empty Pages list. Contains no tokens."""
    out = []
    try:
        me = requests.get(f"{GRAPH_URL}/me", params={"fields": "id,name", "access_token": user_token}).json()
        out.append(f"me={me.get('name')}/{me.get('id')}")
        acc = requests.get(f"{GRAPH_URL}/me/accounts", params={"fields": "id,name", "access_token": user_token}).json()
        out.append(f"accounts={json.dumps(acc)[:200]}")
        dbg = requests.get(f"{GRAPH_URL}/debug_token", params={
            "input_token": user_token, "access_token": f"{APP_ID}|{APP_SECRET}",
        }).json().get("data", {})
        out.append(f"granular_scopes={json.dumps(dbg.get('granular_scopes'))[:300]}")
        out.append(f"type={dbg.get('type')}")
    except Exception as e:
        out.append(f"diag_error={e}")
    return "; ".join(out)


def get_page(page_id: str, user_token: str) -> dict:
    resp = requests.get(f"{GRAPH_URL}/{page_id}", params={
        "fields": "id,name,access_token", "access_token": user_token,
    })
    resp.raise_for_status()
    return resp.json()


def list_granted_permissions(user_token: str) -> list:
    """Permissions the user actually granted — for diagnosing an empty Pages list."""
    resp = requests.get(f"{GRAPH_URL}/me/permissions", params={"access_token": user_token})
    resp.raise_for_status()
    return [p["permission"] for p in resp.json().get("data", []) if p.get("status") == "granted"]


def publish_to_facebook_page(page_id: str, page_access_token: str, message: str,
                             image_url: str = None, image_urls: list = None) -> str:
    """Returns the published post's id."""
    images = list(dict.fromkeys(image_urls or ([image_url] if image_url else [])))[:3]
    if len(images) > 1:
        media_ids = []
        for url in images:
            upload = requests.post(f"{GRAPH_URL}/{page_id}/photos", data={
                "url": url, "published": "false", "access_token": page_access_token,
            })
            _check(upload)
            media_ids.append(upload.json()["id"])
        resp = requests.post(f"{GRAPH_URL}/{page_id}/feed", data={
            "message": message,
            "attached_media": json.dumps([{"media_fbid": media_id} for media_id in media_ids]),
            "access_token": page_access_token,
        })
    elif images:
        resp = requests.post(f"{GRAPH_URL}/{page_id}/photos", data={
            "url": images[0], "caption": message, "access_token": page_access_token,
        })
    else:
        resp = requests.post(f"{GRAPH_URL}/{page_id}/feed", data={
            "message": message, "access_token": page_access_token,
        })
    _check(resp)
    return resp.json()["id"]


def _check(resp):
    """raise_for_status, but keeps Graph API's error message in the exception."""
    if not resp.ok:
        raise requests.HTTPError(f"{resp.status_code} from {resp.url.split('?')[0]}: {resp.text[:400]}", response=resp)
    return resp


def _wait_for_container(container_id: str, token: str, timeout: int = 60) -> None:
    """Instagram processes the image after /media returns; publishing before the
    container is FINISHED gives a 400."""
    deadline = time.time() + timeout
    while True:
        st = _check(requests.get(f"{GRAPH_URL}/{container_id}", params={
            "fields": "status_code,status", "access_token": token,
        })).json()
        code = st.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process the image: {st.get('status') or code}")
        if time.time() > deadline:
            raise RuntimeError(f"Instagram media still processing after {timeout}s (status {code}).")
        time.sleep(2)


def publish_to_instagram(ig_user_id: str, page_access_token: str, caption: str,
                         image_url: str = None, image_urls: list = None) -> str:
    """Two-step publish per Meta's Content Publishing API. Returns the
    published media's id. image_url must be a publicly reachable HTTPS URL —
    MLSGrid's Media URLs should work, but verify resolution/aspect ratio
    meets Instagram's requirements before relying on this for every listing."""
    images = list(dict.fromkeys(image_urls or ([image_url] if image_url else [])))[:3]
    if len(images) > 1:
        children = []
        for url in images:
            child_resp = requests.post(f"{GRAPH_URL}/{ig_user_id}/media", data={
                "image_url": url, "is_carousel_item": "true", "access_token": page_access_token,
            })
            _check(child_resp)
            children.append(child_resp.json()["id"])
        container_resp = requests.post(f"{GRAPH_URL}/{ig_user_id}/media", data={
            "media_type": "CAROUSEL", "children": ",".join(children),
            "caption": caption, "access_token": page_access_token,
        })
    else:
        container_resp = requests.post(f"{GRAPH_URL}/{ig_user_id}/media", data={
            "image_url": images[0], "caption": caption, "access_token": page_access_token,
        })
    _check(container_resp)
    container_id = container_resp.json()["id"]
    _wait_for_container(container_id, page_access_token)

    publish_resp = requests.post(f"{GRAPH_URL}/{ig_user_id}/media_publish", data={
        "creation_id": container_id, "access_token": page_access_token,
    })
    _check(publish_resp)
    return publish_resp.json()["id"]
