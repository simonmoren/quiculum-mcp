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
import html
import json
import os
import re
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


def _text(s: str | None) -> str:
    """Gör om Quiculums HTML-text till vanlig text."""
    if not s:
        return ""
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    lines = [" ".join(line.split()) for line in s.splitlines()]
    return "\n".join(line for line in lines if line)


def _pct(part: int | float, total: int | float) -> float | None:
    return round(100 * part / total, 1) if total else None


@mcp.tool()
async def get_lunch_menu(start_date: str | None = None, days: int = 5) -> list[dict]:
    """Skolans lunchmeny. start_date som YYYY-MM-DD (standard: idag), days = antal dagar framåt (max 31)."""
    start = _parse_date(start_date)
    end = start + timedelta(days=max(1, min(days, 31)) - 1)
    menus = await _get("/api/lunchmenu/")
    out = [
        {"date": _d(m.get("date")), "menu": _text(m.get("text"))}
        for m in menus
        if start.isoformat() <= _d(m.get("date")) <= end.isoformat()
    ]
    return sorted(out, key=lambda m: m["date"])


@mcp.tool()
async def get_courses_and_grades() -> dict:
    """Mina kurser med betyg och status, samt meritvärde. Status-koderna kommer direkt från Quiculum."""
    me = await _me()
    courses = await _get(f"/api/students/{me}/studyoverview")
    gradings = {g.get("courseId"): g for g in await _get(f"/api/students/{me}/studyoverview/gradings")}
    try:
        merit = await _get(f"/api/students/{me}/meritvalues")
    except RuntimeError:
        merit = None

    out = []
    for c in courses:
        g = gradings.get(c.get("courseId")) or {}
        out.append(
            {
                "course": c.get("courseName"),
                "grade": g.get("grade"),
                "failed": g.get("hasFailedGrade", False),
                "status": c.get("studentCourseStatus"),
                "grade_type": c.get("gradeType"),
                "teachers": ", ".join(c.get("teacherNames") or []),
            }
        )
    out.sort(key=lambda c: (c["grade"] is None, c["course"] or ""))
    result: dict[str, Any] = {"courses": out}
    if merit:
        result["merit"] = {
            "merit_value": merit.get("meritValue"),
            "grade_points": merit.get("gradePoints"),
            "comparative_points": merit.get("comparativePoints"),
            "merit_points": merit.get("meritPoints"),
        }
    return result


@mcp.tool()
async def get_assessments(course: str | None = None) -> list[dict]:
    """Omdömen per kurs, med lärarens kommentar (ofta provresultat, t.ex. "Prov 1: 11/9/2 B").
    course = filtrera på kursnamn (del av namnet räcker, t.ex. "Fysik"). Kurser utan publicerat omdöme visas inte."""
    me = await _me()
    courses = await _get(f"/api/students/{me}/studyoverview")
    if course:
        courses = [c for c in courses if course.lower() in (c.get("courseName") or "").lower()]

    async def one(c: dict) -> dict | None:
        try:
            j = await _get(f"/api/students/{me}/courses/{c.get('courseId')}/simplejudgement")
        except RuntimeError:
            return None
        if not j or not j.get("published"):
            return None
        return {
            "course": j.get("courseName") or c.get("courseName"),
            "level": j.get("scaleText"),
            "comment": _text(j.get("text")),
            "updated": j.get("updatedTime"),
        }

    out = [r for r in await asyncio.gather(*(one(c) for c in courses)) if r]
    out.sort(key=lambda r: r["updated"] or "", reverse=True)

    # Delbedömningar (används inte av alla skolor)
    try:
        partial = await _get(f"/api/students/{me}/studyoverview/partialjudgements")
    except RuntimeError:
        partial = []
    names = {c.get("courseId"): c.get("courseName") for c in courses}
    for p in partial or []:
        out.append(
            {
                "course": ", ".join(str(names.get(i, i)) for i in p.get("courseIds") or []),
                "level": p.get("judgement") or p.get("grade") or p.get("name") or p.get("title"),
                "comment": _text(p.get("comment") or p.get("text") or p.get("description")),
                "updated": p.get("date") or p.get("createdDate"),
            }
        )
    return out


@mcp.tool()
async def get_attendance(from_date: str | None = None, to_date: str | None = None) -> dict:
    """Min frånvaro, totalt och per kurs. Datum som YYYY-MM-DD (standard: från 1 augusti i år/läsåret till idag)."""
    me = await _me()
    today = date.today()
    default_from = date(today.year if today.month >= 8 else today.year - 1, 8, 1)
    start = _parse_date(from_date) if from_date else default_from
    end = _parse_date(to_date)

    total = await _get(
        "/api/attendancesummary",
        {"studentId": me, "startDate": start.isoformat(), "endDate": end.isoformat()},
    )
    per_course = await _get(
        f"/api/students/{me}/studyoverview/attendance",
        {"fromDate": start.isoformat(), "toDate": end.isoformat()},
    )
    names = {c.get("courseId"): c.get("courseName") for c in await _get(f"/api/students/{me}/studyoverview")}

    def row(a: dict) -> dict:
        t = a.get("minutesTotal") or 0
        return {
            "minutes_absent": a.get("minutesAbsent") or 0,
            "minutes_invalid_absent": a.get("minutesInvalidAbsent") or 0,
            "minutes_total": t,
            "absent_percent": _pct(a.get("minutesAbsent") or 0, t),
            "invalid_absent_percent": _pct(a.get("minutesInvalidAbsent") or 0, t),
        }

    courses = [{"course": names.get(a.get("courseId"), a.get("courseId")), **row(a)} for a in per_course]
    courses.sort(key=lambda c: -(c["absent_percent"] or 0))
    return {"from": start.isoformat(), "to": end.isoformat(), "total": row(total), "courses": courses}


@mcp.tool()
async def get_messages(limit: int = 10) -> dict:
    """Mina senaste meddelanden i Quiculum. Läser bara: meddelandena markeras inte som lästa."""
    params = {"skip": 0, "take": max(1, min(limit, 50))}
    data = await _get("/api/messages/received", params)
    out = []
    for m in data.get("items", []):
        sender = m.get("sender") or {}
        out.append(
            {
                "time": (m.get("time") or "")[:16],
                "from": sender.get("name") or f"{sender.get('firstName', '')} {sender.get('lastName', '')}".strip(),
                "role": m.get("senderRoleTranslated"),
                "subject": m.get("subject"),
                "text": _text(m.get("text")),
                "attachments": len(m.get("attachments") or []),
            }
        )
    return {"unread": data.get("countNew"), "total": data.get("countAll"), "messages": out}


@mcp.tool()
async def get_assignments() -> list[dict]:
    """Mina uppgifter och inlämningar med status (t.ex. NotSubmitted, Submitted)."""
    me = await _me()
    data = await _get("/api/assignments")
    items = data.get("items", []) if isinstance(data, dict) else data
    out = []
    for a in items:
        mine = next(
            (p for p in a.get("assignmentParticipants") or [] if p.get("studentId") == me),
            (a.get("assignmentParticipants") or [{}])[0],
        )
        out.append(
            {
                "title": a.get("title"),
                "course": a.get("course"),
                "teacher": a.get("owner"),
                "start": f"{_d(a.get('startDate'))} {a.get('startTime') or ''}".strip(),
                "due": f"{_d(a.get('endDate'))} {a.get('endTime') or ''}".strip(),
                "status": mine.get("status"),
                "type": a.get("type"),
            }
        )
    out.sort(key=lambda a: a["due"])
    return out


@mcp.tool()
async def get_teachers() -> list[dict]:
    """Mina lärare och mentorer, med ämnen."""
    me = await _me()
    teachers = await _get(f"/api/students/{me}/teachers")
    out = [
        {
            "name": f"{t.get('firstName', '')} {t.get('lastName', '')}".strip() or t.get("name"),
            "alias": t.get("alias"),
            "mentor": t.get("isMentor", False),
            "subjects": t.get("subjectNames") or [],
        }
        for t in teachers
        if t.get("active", True)
    ]
    out.sort(key=lambda t: (not t["mentor"], t["name"]))
    return out


@mcp.tool()
async def get_notifications(limit: int = 10) -> list[dict]:
    """Mina senaste notiser i Quiculum (nya prov, uppgifter, meddelanden osv.)."""
    data = await _get("/api/systemnotices", {"skip": 0, "take": max(1, min(limit, 50))})
    return [
        {
            "time": (n.get("time") or "")[:16],
            "title": n.get("title"),
            "text": _text(n.get("text")),
            "module": (n.get("module") or {}).get("name") or n.get("moduleId"),
            "seen": n.get("isViewed"),
        }
        for n in data.get("items", [])
    ]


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
    # Resten testas bara att de svarar, så att inget personligt skrivs ut i onödan
    for name, fn in [
        ("lunch", lambda: get_lunch_menu(None, 1)),
        ("kurser_och_betyg", get_courses_and_grades),
        ("omdomen", get_assessments),
        ("franvaro", lambda: get_attendance(None, None)),
        ("meddelanden", lambda: get_messages(3)),
        ("uppgifter", get_assignments),
        ("larare", get_teachers),
        ("notiser", lambda: get_notifications(3)),
    ]:
        try:
            r = await fn()
            n = len(r) if isinstance(r, list) else len(r.get("courses") or r.get("messages") or r)
            print(f"OK   {name} ({n})")
        except Exception as e:  # noqa: BLE001
            print(f"FEL  {name}: {e}")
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
