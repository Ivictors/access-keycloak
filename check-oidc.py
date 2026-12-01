"""Exercise the imported Keycloak client and user through Authorization Code + PKCE."""

import base64
import hashlib
from html.parser import HTMLParser
import http.cookiejar
import json
import os
import secrets
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener


ISSUER = "http://localhost:8180/realms/access-lab"
CALLBACK = "http://localhost:8000/?oidc_callback=1"
stage = "setup"


class LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.fields = {}
        self.in_form = False

    def handle_starttag(self, tag, attrs):
        if tag == "form":
            attributes = dict(attrs)
            if attributes.get("id") == "kc-form-login":
                self.action = attributes.get("action")
                self.in_form = True
        elif tag == "input" and self.in_form:
            attributes = dict(attrs)
            if attributes.get("name"):
                self.fields[attributes["name"]] = attributes.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


class StopAtCallback(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if newurl.startswith("http://localhost:8000/"):
            raise CallbackReached(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


class CallbackReached(Exception):
    pass


def require(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Missing {name}")
    return value


def post_form(opener, url, fields):
    body = urlencode(fields).encode("utf-8")
    return opener.open(Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=10)


def main():
    global stage
    client_secret = require("ACCESS_WEB_OIDC_CLIENT_SECRET")
    password = require("ACCESS_LAB_USER_PASSWORD")
    cookies = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookies), StopAtCallback())

    stage = "discovery"
    with opener.open(ISSUER + "/.well-known/openid-configuration", timeout=10) as response:
        discovery = json.load(response)
    assert discovery["issuer"] == ISSUER

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    authorize_url = discovery["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": "access-web",
        "redirect_uri": CALLBACK,
        "scope": "openid",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })

    stage = "authorization"
    with opener.open(authorize_url, timeout=10) as response:
        html = response.read().decode("utf-8")
    form = LoginForm()
    form.feed(html)
    assert form.action, "Keycloak did not show the access-web login form"
    # Python CookieJar does not treat localhost as a secure cookie exception.
    for cookie in cookies:
        if cookie.domain == "localhost.local":
            cookie.secure = False

    try:
        stage = "login"
        post_form(opener, form.action, form.fields | {"username": "access-admin", "password": password})
    except CallbackReached as callback:
        query = parse_qs(urlparse(str(callback)).query)
    else:
        raise AssertionError("Login did not redirect to the configured callback")

    assert query.get("state") == [state], "OIDC state mismatch"
    code = query.get("code", [None])[0]
    assert code, f"Authorization failed: {query.get('error', ['unknown'])[0]}"
    stage = "token exchange"
    with post_form(opener, discovery["token_endpoint"], {
        "grant_type": "authorization_code",
        "client_id": "access-web",
        "client_secret": client_secret,
        "redirect_uri": CALLBACK,
        "code": code,
        "code_verifier": verifier,
    }) as response:
        token = json.load(response)
    assert token.get("access_token"), "No access token returned"
    assert token.get("id_token"), "No ID token returned"
    print("PASS: discovery, imported user/client credentials, and PKCE S256 code exchange")


if __name__ == "__main__":
    try:
        main()
    except (AssertionError, HTTPError, URLError, ValueError) as error:
        status = f" HTTP {error.code}" if isinstance(error, HTTPError) else ""
        print(f"OIDC check failed during {stage}: {type(error).__name__}{status}", file=sys.stderr)
        sys.exit(1)
