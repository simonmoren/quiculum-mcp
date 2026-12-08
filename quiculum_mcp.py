"""
Quiculum MCP-server (schema och provschema).

Inofficiell, inte kopplad till Quiculum. Skolans adress ställs in med
miljövariablerna QUICULUM_BASE och QUICULUM_SCHOOL (se README).

Kommandon:
    python quiculum_mcp.py set-password    # spara e-post och lösenord i datorns nyckelring (en gång)
    python quiculum_mcp.py test            # logga in i bakgrunden och visa morgondagens schema
    python quiculum_mcp.py login           # manuell inloggning i ett synligt fönster (reserv)
    python quiculum_mcp.py clear-password  # ta bort sparade uppgifter
    python quiculum_mcp.py                 # starta MCP-servern (det är detta Claude kör)

När Quiculum-sessionen har gått ut loggar servern in igen själv via
"Logga in med Microsoft", med uppgifterna från nyckelringen.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import keyring
from mcp.server.fastmcp import FastMCP
from playwright.async_api import BrowserContext, Page, async_playwright

BASE = os.environ.get("QUICULUM_BASE", "https://jgy.quiculum.se")
SCHOOL = os.environ.get("QUICULUM_SCHOOL", "wargentin")
PROFILE_DIR = Path(
    os.environ.get("QUICULUM_PROFILE", Path.home() / ".quiculum-mcp" / "profile")
)
LOGIN_TEXT = os.environ.get("QUICULUM_LOGIN_TEXT", "Logga in med Microsoft")
KEYRING_SERVICE = "quiculum-mcp"

mcp = FastMCP("quiculum")

_pw = None
_ctx: BrowserContext | None = None
_student_id: int | None = None
_ctx_lock = asyncio.Lock()
_login_lock = asyncio.Lock()


class NotLoggedIn(RuntimeError):
    pass


# ------------------------------------------------------------ credentials ---


def _credentials() -> tuple[str, str] | None:
    email = keyring.get_password(KEYRING_SERVICE, "email")
    if not email:
        return None
    password = keyring.get_password(KEYRING_SERVICE, email)
    return (email, password) if password else None


def set_password() -> None:
    email = input("Skolmejl (t.ex. fornamn.efternamn@skolan.se): ").strip()
    password = getpass.getpass("Lösenord (syns inte när du skriver): ")
    keyring.set_password(KEYRING_SERVICE, "email", email)
    keyring.set_password(KEYRING_SERVICE, email, password)
    print("Sparat i nyckelringen. Kör 'python quiculum_mcp.py test' för att prova.")


def clear_password() -> None:
    email = keyring.get_password(KEYRING_SERVICE, "email")
    for user in filter(None, [email, "email"]):
        try:
            keyring.delete_password(KEYRING_SERVICE, user)
        except keyring.errors.PasswordDeleteError:
            pass
    print("Uppgifterna är borttagna ur nyckelringen.")


# ---------------------------------------------------------------- session ---


async def _context() -> BrowserContext:
    """Starta (en gång) en headless webbläsare med en sparad profil."""
    global _pw, _ctx
    async with _ctx_lock:
        if _ctx is None:
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            _pw = await async_playwright().start()
            _ctx = await _pw.chromium.launch_persistent_context(
                str(PROFILE_DIR), headless=os.environ.get("QUICULUM_SHOW") != "1"
            )
        return _ctx


async def _logged_in(ctx: BrowserContext) -> bool:
    resp = await ctx.request.get(
        f"{BASE}/api/account/userinfo",
        headers={"Accept": "application/json"},
        max_redirects=0,
    )
    return resp.ok and "json" in resp.headers.get("content-type", "")


async def _visible(page: Page, selector: str) -> bool:
    try:
        return await page.locator(selector).first.is_visible()
    except Exception:
        return False


async def _auto_login(ctx: BrowserContext, timeout_s: int = 60) -> None:
    """Logga in via 'Logga in med Microsoft' med uppgifterna i nyckelringen."""
    creds = _credentials()
    if creds is None:
        raise NotLoggedIn(
            "Inga sparade uppgifter. Kör: python quiculum_mcp.py set-password"
        )
    email, password = creds

    page = await ctx.new_page()
    try:
        await page.goto(f"{BASE}/{SCHOOL}")
        main = page
        last_ms_click = 0.0

        filled_email = filled_password = False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            # Klart så fort Quiculum svarar som inloggad, oavsett vilket fönster vi är i
            if await _logged_in(ctx):
                return

            # Microsoft-inloggningen kan öppnas i ett eget popup-fönster:
            # jobba alltid i det senast öppnade fönstret som fortfarande finns.
            open_pages = [p for p in ctx.pages if not p.is_closed()]
            page = open_pages[-1] if open_pages else main
            host = urlparse(page.url).netloc

            # Quiculums inloggningssida: (om)klicka "Logga in med Microsoft"
            # högst var 5:e sekund, ifall en popup eller banner kom i vägen första gången.
            if host == urlparse(BASE).netloc:
                if (
                    time.monotonic() - last_ms_click > 5
                    and await _visible(page, f"text={LOGIN_TEXT}")
                ):
                    await page.get_by_text(LOGIN_TEXT).first.click()
                    last_ms_click = time.monotonic()
                await asyncio.sleep(1)
                continue

            # Microsoft: felmeddelande (fel lösenord, låst konto osv.)
            for err in ("#passwordError", "#usernameError", "#errorText"):
                if await _visible(page, err):
                    msg = (await page.locator(err).first.inner_text()).strip()
                    raise NotLoggedIn(
                        f"Microsoft nekade inloggningen: {msg} "
                        "Kör 'python quiculum_mcp.py set-password' om lösenordet ändrats."
                    )

            # Skolans egen inloggningssida (ADFS, t.ex. login.skolan.se) efter e-posten.
            # ADFS kan visa användarnamn och lösenord på samma sida, eller i två
            # steg (först användarnamn + "Nästa", sedan lösenord). Hantera båda.
            if "/adfs/" in page.url.lower():
                pw_sel = "#passwordInput, input[type=password]"
                if not filled_password and await _visible(page, pw_sel):
                    if await _visible(page, "#userNameInput") and not (
                        await page.input_value("#userNameInput")
                    ).strip():
                        await page.fill("#userNameInput", email)
                    await page.locator(pw_sel).first.fill(password)
                    if await _visible(page, "#submitButton"):
                        await page.click("#submitButton")
                    else:
                        await page.locator(pw_sel).first.press("Enter")
                    filled_password = True
                elif not filled_password and await _visible(page, "#userNameInput"):
                    # Steg 1 av 2: bara användarnamn på sidan
                    if not (await page.input_value("#userNameInput")).strip():
                        await page.fill("#userNameInput", email)
                    if await _visible(page, "#nextButton"):
                        await page.click("#nextButton")
                    elif await _visible(page, "#submitButton"):
                        await page.click("#submitButton")
                    else:
                        await page.press("#userNameInput", "Enter")
                    await asyncio.sleep(2)
                await asyncio.sleep(1)
                continue

            # Kontoväljaren ("Välj ett konto")
            safe = email.replace("\\", "").replace("'", "")
            tile = page.locator(f"[data-test-id='{safe}'], div.table[role=button]:has-text('{safe}')")
            if await tile.count() and await tile.first.is_visible():
                await tile.first.click()

            # E-post
            elif not filled_email and await _visible(page, "input[name=loginfmt]"):
                await page.fill("input[name=loginfmt]", email)
                await page.press("input[name=loginfmt]", "Enter")
                filled_email = True

            # Lösenord
            elif not filled_password and await _visible(page, "input[name=passwd]"):
                await page.fill("input[name=passwd]", password)
                await page.press("input[name=passwd]", "Enter")
                filled_password = True

            # "Vill du förbli inloggad?" -> Ja
            elif await _visible(page, "#KmsiCheckboxField, #KmsiDescription"):
                await page.click("#idSIButton9")

            await asyncio.sleep(1)

        shot = PROFILE_DIR.parent / "debug.png"
        try:
            await page.screenshot(path=str(shot), full_page=True)
        except Exception:
            pass
        fields = ""
        try:
            fields = await page.evaluate(
                "() => [...document.querySelectorAll('input,button')]"
                ".filter(e => e.offsetParent !== null && e.type !== 'hidden')"
                ".map(e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.type ? '[' + e.type + ']' : ''))"
                ".join(', ')"
            )
        except Exception:
            pass
        raise NotLoggedIn(
            "Den automatiska inloggningen blev inte klar. "
            f"Fastnade på: {page.url.split('?')[0]} "
            f"(steg: e-post={'ja' if filled_email else 'nej'}, lösenord={'ja' if filled_password else 'nej'}). "
            f"Synliga fält: {fields or 'okänt'}. "
            f"Skärmbild sparad i {shot}"
        )
    finally:
        for p in ctx.pages:
            try:
                await p.close()
            except Exception:
                pass


async def _get(path: str, params: list[tuple[str, Any]] | dict[str, Any] | None = None) -> Any:
    """GET mot Quiculums interna API. Loggar in automatiskt om sessionen gått ut."""
    ctx = await _context()
    url = f"{BASE}{path}" + (f"?{urlencode(params)}" if params else "")

    for attempt in range(2):
        resp = await ctx.request.get(
            url, headers={"Accept": "application/json"}, max_redirects=0
        )
        ctype = resp.headers.get("content-type", "")
        if resp.ok and "json" in ctype:
            return await resp.json()
        if resp.status in (301, 302, 401, 403) or "json" not in ctype:
            if attempt == 0:
                async with _login_lock:
                    if not await _logged_in(ctx):
                        await _auto_login(ctx)
                continue
        raise RuntimeError(f"Quiculum svarade {resp.status} på {path}")
    raise NotLoggedIn("Kunde inte logga in i Quiculum. Kör: python quiculum_mcp.py login")


async def _me() -> int:
    global _student_id
    if _student_id is None:
        info = await _get("/api/account/userinfo")
        _student_id = int(info["studentId"])
    return _student_id


def _d(s: str | None) -> str:
    return (s or "")[:10]


def _end_time(start: str, minutes: int) -> str:
    t = datetime.strptime(start, "%H:%M") + timedelta(minutes=minutes or 0)
    return t.strftime("%H:%M")


def _parse_date(s: str | None) -> date:
    return date.fromisoformat(s) if s else date.today()


# ------------------------------------------------------------------ tools ---


@mcp.tool()
async def get_schedule(start_date: str | None = None, days: int = 5) -> list[dict]:
    """Hämta mitt schema. start_date som YYYY-MM-DD (standard: idag), days = antal dagar framåt (max 14)."""
    start = _parse_date(start_date)
    days = max(1, min(days, 14))
    dates = [(start + timedelta(i)).isoformat() for i in range(days)]
    params = [("type", "Student"), ("id", await _me())] + [("dates", d) for d in dates]
    data = await _get("/api/scheduledays", params)

    out = []
    for day in data:
        lessons = []
        for a in day.get("scheduleActivities", []):
            if a.get("noLesson"):
                continue
            lessons.append(
                {
                    "start": a.get("startTime"),
                    "end": _end_time(a.get("startTime", "00:00"), a.get("duration", 0)),
                    "course": a.get("courseName") or a.get("teachingGroupName"),
                    "room": a.get("locationName"),
                    "teacher": ", ".join(a.get("teacherNames") or []),
                    "info": a.get("publicInfo") or "",
                }
            )
        lessons.sort(key=lambda l: l["start"] or "")
        out.append({"date": _d(day.get("date")), "day": day.get("title"), "lessons": lessons})
    return out


@mcp.tool()
async def get_upcoming_tests(days_ahead: int = 60) -> list[dict]:
    """Hämta kommande prov och inlämningar från provschemat som gäller mig."""
    me = await _me()
    today = date.today().isoformat()
    until = (date.today() + timedelta(days=max(1, days_ahead))).isoformat()
    events = await _get("/api/calendarevents")

    out = []
    for e in events:
        d = _d(e.get("date"))
        if not d or not (today <= d <= until) or me not in (e.get("studentIds") or []):
            continue
        out.append(
            {
                "date": d,
                "start": e.get("startTime"),
                "end": e.get("endTime"),
                "title": e.get("title"),
                "category": (e.get("category") or {}).get("name"),
                "teacher": f"{e.get('creatorFirstName', '')} {e.get('creatorLastName', '')}".strip(),
                "text": e.get("text") or "",
            }
        )
    out.sort(key=lambda x: (x["date"], x["start"] or ""))
    return out


# ---------------------------------------------------------- CLI-kommandon ---


async def manual_login() -> None:
    """Reserv: synligt fönster där du loggar in själv."""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(f"{BASE}/{SCHOOL}")
        print("Logga in i fönstret. Väntar...")
        deadline = time.monotonic() + 5 * 60
        while not await _logged_in(ctx):
            if time.monotonic() > deadline:
                raise SystemExit("Gav upp efter 5 minuter.")
            await asyncio.sleep(2)
        print("Inloggad. Sessionen är sparad.")
        await ctx.close()


async def test() -> None:
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    schedule = await get_schedule(tomorrow, 1)
    tests = await get_upcoming_tests(30)
    print(json.dumps({"schema_imorgon": schedule, "prov_30_dagar": tests}, ensure_ascii=False, indent=2))
    if _ctx:
        await _ctx.close()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "set-password":
        set_password()
    elif cmd == "clear-password":
        clear_password()
    elif cmd == "login":
        asyncio.run(manual_login())
    elif cmd == "test":
        asyncio.run(test())
    else:
        mcp.run()
