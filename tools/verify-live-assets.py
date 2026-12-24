#!/usr/bin/env python3
"""Assert the stamped code assets are the bytes this build produced, at the edge.

    python tools/verify-live-assets.py dist/site
    python tools/verify-live-assets.py dist/site --purge-on-drift

Why this exists: `hub.js?v=<build>` and `styles.css?v=<build>` are cached by the
URL, so the edge keeps whatever it cached first. On 2026-12-24 the deploy
flipped the HTML before the CSS finished propagating: the first request for the
brand-new `styles.css?v=0fdafc8cf6ed` fetched the previous file. Nothing in the
pipeline noticed, because every existing check only asks whether the URL answers
200.

So this compares content, not status: sha256 of what the edge serves against
what sits in `dist/site`. Drift prints `STALE <url>` lines.

Recovery is in two steps, in this order. First *wait* (--heal-wait): those URLs
now carry a bounded `max-age` (site/_headers), so a wrong fill expires on its own
and needs no special permission — that is the whole reason the expiry is not a
year. How long "on its own" is belongs to the zone, not to this file: hub's
Cache Rule widens static extensions to four hours, so a healed `data/pages/*`
shows up inside the window and a poisoned `styles.css` usually does not. Then
`--purge-on-drift` clears the exact URLs through the Cloudflare Purge Cache API
and re-checks, up to --attempts times.
Purging needs a token with Zone > Cache Purge (edit) and Zone > Settings (read)
on --zone-name; the Pages token used for the deploy does not always have them,
and the tool says so loudly rather than pretending the site is fine.

Exit codes: 0 = edge matches the build (immediately or after propagation),
3 = still stale after waiting and purging (or purging was not possible),
1 = the check itself could not run.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import json
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "https://hub.acowork.ai"


class Unverifiable(Exception):
    """The edge would not answer; staleness is unknown, not proven."""
API = "https://api.cloudflare.com/client/v4"
# the same shape tools/build-site.py::stamp_asset_versions writes
STAMPED = re.compile(r'(?<!//)([\w./-]+\.(?:js|css))\?v=([^"\'\s]+)')


def fetch(url: str, token: str = "", timeout: int = 30) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"user-agent": "acowork-hub-check"})
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:  # a 404 is an answer, not a crash
        return e.code, e.read()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stamped_assets(site_dir) -> list[tuple[str, str]]:
    html = (site_dir / "index.html").read_text(encoding="utf-8")
    out: list[tuple[str, str]] = []
    for path, stamp in STAMPED.findall(html):
        clean = path.lstrip("./")
        if (site_dir / clean).exists() and (clean, stamp) not in out:
            out.append((clean, stamp))
    return out


def drift(site_dir, base: str, assets) -> list[str]:
    """Return the live URLs whose bytes are not the build's bytes."""
    stale = []
    for path, stamp in assets:
        url = "%s/%s?v=%s" % (base.rstrip("/"), path, stamp)
        # build-site.py hashes code with line endings normalised to LF, for the
        # same reason it does: a Windows checkout and a CI checkout must agree
        # on the build id. Compare on the same basis or this cries wolf.
        local = (site_dir / path).read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        status, body = fetch(url)
        want, got = sha256(local), sha256(body)
        if status in (403, 429) or status >= 500:
            print("::error::cannot verify %s: HTTP %s (the edge refused to answer)" % (url, status))
            raise Unverifiable(url, status)
        if status != 200:
            print("  FAIL %s -> HTTP %s" % (url, status))
            stale.append(url)
        elif want != got:
            print("  STALE %s   served %s (%d B) != built %s (%d B)"
                  % (url, got[:12], len(body), want[:12], len(local)))
            print("STALE " + url)
            stale.append(url)
        else:
            print("  ok    %s?v=%s  %s (%d B)" % (path, stamp, got[:12], len(body)))
    return stale


def zone_id(token: str, zone_name: str) -> str:
    status, body = fetch("%s/zones?name=%s" % (API, zone_name), token)
    doc = json.loads(body or b"{}")
    if status != 200 or not doc.get("success"):
        raise RuntimeError("zone lookup for %r failed (HTTP %s): %s"
                           % (zone_name, status, doc.get("errors") or body[:200]))
    results = doc.get("result") or []
    if not results:
        raise RuntimeError("no Cloudflare zone named %r is visible to this token" % zone_name)
    return results[0]["id"]


def purge(token: str, zid: str, urls: list[str]) -> None:
    req = urllib.request.Request(
        "%s/zones/%s/purge_cache" % (API, zid),
        data=json.dumps({"files": urls[:30]}).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json",
                 "user-agent": "acowork-hub-check"},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        doc = json.loads(resp.read() or b"{}")
    if not doc.get("success"):
        raise RuntimeError("purge rejected: %s" % (doc.get("errors"),))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("site_dir", help="the directory that was deployed (dist/site)")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--zone-name", default="acowork.ai")
    ap.add_argument("--purge-on-drift", action="store_true")
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--settle", type=int, default=6, help="seconds to wait after a purge")
    ap.add_argument("--heal-wait", type=int, default=90,
                    help="seconds to let a stale edge entry expire before purging (0 disables)")
    ap.add_argument("--heal-interval", type=int, default=15, help="seconds between rechecks")
    args = ap.parse_args()

    from pathlib import Path
    site_dir = Path(args.site_dir)
    if not (site_dir / "index.html").exists():
        print("verify-live-assets: %s has no index.html - build the site first" % site_dir)
        return 1

    token = ""
    if args.purge_on_drift:
        # read it now, but only *need* it if something actually drifted: a
        # healthy deploy must not fail because a secret is scoped narrowly.
        token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()

    assets = stamped_assets(site_dir)
    if not assets:
        print("verify-live-assets: no ?v= stamped assets in %s/index.html" % site_dir)
        return 1
    print("checking %d stamped asset(s) against %s" % (len(assets), args.base))

    try:
        stale = drift(site_dir, args.base, assets)
    except Unverifiable as e:
        print("verify-live-assets: unverifiable (%s) - rerun later, or check the "
              "zone's bot protection; this is NOT reported as stale" % e)
        return 1
    if not stale:
        print("EDGE OK")
        return 0

    # A stale fill inside the propagation window is expected, and since the
    # stamped URLs now expire (see site/_headers) it is also temporary. Wait it
    # out before reaching for the purge API, which the deploy token is usually
    # not allowed to call: expiring is the recovery this pipeline owns.
    deadline = time.time() + args.heal_wait
    while stale and time.time() < deadline:
        print("  %d stale URL(s); waiting up to %ds for the edge to expire them "
              "(recheck in %ds)" % (len(stale), args.heal_wait, args.heal_interval))
        time.sleep(args.heal_interval)
        try:
            stale = drift(site_dir, args.base, assets)
        except Unverifiable as e:
            print("verify-live-assets: unverifiable while waiting (%s)" % e)
            return 1
    if not stale:
        print("EDGE OK after propagation")
        return 0

    if not args.purge_on_drift:
        print("%d stale URL(s); rerun with --purge-on-drift to clear them" % len(stale))
        return 3
    if not token:
        print("::error::%d stale URL(s), but CLOUDFLARE_API_TOKEN is not set so they "
              "cannot be purged - purge them from the dashboard, or grant the token "
              "Zone > Cache Purge (edit)" % len(stale))
        return 3

    for attempt in range(1, args.attempts + 1):
        try:
            zid = zone_id(token, args.zone_name)
            print("purging %d url(s) in zone %s (%s), attempt %d"
                  % (len(stale), args.zone_name, zid[:8] + "...", attempt))
            purge(token, zid, stale)
        except Exception as e:  # permission problems are the common case
            print("::error::cannot purge via the Cloudflare API: %s" % e)
            print("the token needs Zone > Cache Purge (edit) and Zone > Settings (read) on %r"
                  % args.zone_name)
            return 3
        time.sleep(args.settle)
        try:
            stale = drift(site_dir, args.base, assets)
        except Unverifiable as e:
            print("verify-live-assets: unverifiable after purge (%s)" % e)
            return 1
        if not stale:
            print("EDGE OK after purge")
            return 0
    print("::error::the edge still serves %d stale asset(s) after %d purge(s)"
          % (len(stale), args.attempts))
    return 3


if __name__ == "__main__":
    sys.exit(main())
