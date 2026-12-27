#!/usr/bin/env python3
"""Sends a push notification the moment Aston Villa's lineup is published.

Run every few minutes by GitHub Actions. All configuration comes from
environment variables (GitHub secrets) - nothing personal lives in this repo.
"""
import json, os, sys, time, datetime as dt, pathlib
import httpx, jwt

FD_KEY = os.environ["FOOTBALL_DATA_KEY"]
AF_KEY = os.environ["API_FOOTBALL_KEY"]
APNS_KEY = os.environ["APNS_KEY_P8"]
APNS_KEY_ID = os.environ["APNS_KEY_ID"]
APNS_TEAM_ID = os.environ["APNS_TEAM_ID"]
TOKENS = [t.strip() for t in os.environ["DEVICE_TOKENS"].split(",") if t.strip()]
BUNDLE_ID = os.environ.get("BUNDLE_ID", "com.peteringham.VillaInghamTicketsSync")
APNS_HOST = "api.sandbox.push.apple.com" if os.environ.get("APNS_ENV", "sandbox") == "sandbox" else "api.push.apple.com"

VILLA_FD, VILLA_AF, VILLA_ESPN = 58, 66, 362
EARLY, LATE = 90 * 60, 20 * 60       # check from 90 min before kick-off to 20 min after
SENT_DIR = pathlib.Path(".sent")
ALIASES = {"man city": "manchester city", "man utd": "manchester united", "man united": "manchester united",
           "spurs": "tottenham", "wolves": "wolverhampton", "nottingham": "nottingham forest",
           "brighton hove": "brighton", "psg": "paris saint germain", "ipswich town": "ipswich",
           "coventry city": "coventry", "leeds united": "leeds", "dortmund": "borussia dortmund"}


def now():
    return dt.datetime.now(dt.timezone.utc)


def in_window(ko):
    delta = (ko - now()).total_seconds()
    return -LATE <= delta <= EARLY


def current_match():
    """Returns (key, home_name, away_name, opponent_name, opponent_full, kickoff) or None."""
    today = now().date()
    r = httpx.get(f"https://api.football-data.org/v4/teams/{VILLA_FD}/matches",
                  params={"dateFrom": str(today - dt.timedelta(days=1)), "dateTo": str(today + dt.timedelta(days=1))},
                  headers={"X-Auth-Token": FD_KEY}, timeout=30)
    r.raise_for_status()
    for m in r.json().get("matches", []):
        ko = dt.datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00"))
        if in_window(ko):
            home, away = m["homeTeam"], m["awayTeam"]
            opp = away if home["id"] == VILLA_FD else home
            return (f"fd{m['id']}", home.get("shortName") or home["name"], away.get("shortName") or away["name"],
                    opp.get("shortName") or opp["name"], opp["name"], ko)
    # Fallback via ESPN: FA Cup, League Cup and European ties.
    for slug in ("eng.fa", "eng.league_cup", "uefa.champions", "uefa.europa"):
        try:
            r = httpx.get(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{VILLA_ESPN}/schedule", timeout=30)
            r.raise_for_status()
        except httpx.HTTPError as e:
            print(f"ESPN {slug} failed: {e}")
            continue
        for e in r.json().get("events", []):
            ko = dt.datetime.strptime(e["date"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            if not in_window(ko):
                continue
            comps = {c["homeAway"]: c["team"] for c in e["competitions"][0]["competitors"]}
            home, away = comps["home"], comps["away"]
            opp = away if "Villa" in home.get("displayName", "") else home
            return (f"espn{e['id']}", home.get("shortDisplayName") or home["displayName"],
                    away.get("shortDisplayName") or away["displayName"],
                    opp.get("shortDisplayName") or opp["displayName"], opp["displayName"], ko)
    return None


def af_get(path, **params):
    r = httpx.get(f"https://v3.football.api-sports.io{path}", params=params,
                  headers={"x-apisports-key": AF_KEY}, timeout=30)
    r.raise_for_status()
    return r.json().get("response", [])


def opponent_team_id(name):
    term = ALIASES.get(name.lower(), name)
    pool = af_get("/teams", search=term)
    def senior(e):
        n = e["team"]["name"].lower()
        return not any(u in n for u in ("u16", "u17", "u18", "u19", "u20", "u21", "u23")) and \
               not any(n.endswith(s) for s in (" ii", " b", " w", " women"))
    pool = [e for e in pool if senior(e)] or pool
    pool = [e for e in pool if e["team"].get("country") == "England"] or pool
    pool.sort(key=lambda e: (e["team"]["name"].lower() != term.lower(), len(e["team"]["name"])))
    return pool[0]["team"]["id"] if pool else None


def fixture_id(opponent, ko):
    opp_id = opponent_team_id(opponent)
    if opp_id is None:
        return None
    for f in af_get("/fixtures/headtohead", h2h=f"{VILLA_AF}-{opp_id}"):
        d = dt.datetime.fromisoformat(f["fixture"]["date"].replace("Z", "+00:00"))
        if abs((d - ko).total_seconds()) < 2 * 86400:
            return f["fixture"]["id"]
    return None


def format_lineup(teams):
    out = []
    for t in teams:
        lines = [f'{t["team"]["name"]} ({t.get("formation") or "-"})']
        lines.append("Starting XI: " + ", ".join(
            f'{(p["player"].get("number") or "")} {p["player"]["name"]}'.strip() for p in t["startXI"]))
        if t.get("substitutes"):
            lines.append("Bench: " + ", ".join(p["player"]["name"] for p in t["substitutes"]))
        out.append("\n".join(lines))
    return "\n\n".join(out)


def send_push(title, body, collapse_id):
    token = jwt.encode({"iss": APNS_TEAM_ID, "iat": int(time.time())}, APNS_KEY,
                       algorithm="ES256", headers={"kid": APNS_KEY_ID})
    payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default", "thread-id": "lineups",
                       "interruption-level": "time-sensitive"}}
    ok = False
    with httpx.Client(http2=True, timeout=30) as client:
        for device in TOKENS:
            r = client.post(f"https://{APNS_HOST}/3/device/{device}", json=payload, headers={
                "authorization": f"bearer {token}", "apns-topic": BUNDLE_ID,
                "apns-push-type": "alert", "apns-priority": "10", "apns-collapse-id": collapse_id})
            print(f"APNs {r.status_code} {r.text}")
            ok = ok or r.status_code == 200
    return ok


def main():
    if os.environ.get("TEST_PUSH") == "true":
        sys.exit(0 if send_push("Lineup push test", "Server push is working.", "lineup-test") else "Test push failed")
    SENT_DIR.mkdir(exist_ok=True)
    found = current_match()
    if not found:
        print("No Villa match in the lineup window.")
        return
    key, home_name, away_name, opp_name, opp_full, ko = found
    marker = SENT_DIR / key
    if marker.exists():
        print("Lineup already pushed for this match.")
        return
    fid = fixture_id(opp_name, ko) or fixture_id(opp_full, ko)
    if not fid:
        print(f"Could not resolve API-Football id for {opp_name}")
        return
    teams = af_get("/fixtures/lineups", fixture=fid)
    if not teams:
        print("Lineup not published yet.")
        return
    title = f"Lineup: {home_name} v {away_name}"
    if send_push(title, format_lineup(teams), f"lineup-{fid}"):
        marker.write_text(json.dumps({"fixture": fid, "sent": now().isoformat()}))
        print("Pushed.")
    else:
        sys.exit("Push failed; will retry next run.")


if __name__ == "__main__":
    main()
