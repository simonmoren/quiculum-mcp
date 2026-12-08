# Quiculum MCP

En MCP-server som låter Claude läsa ditt schema och provschema från Quiculum, så att du kan fråga saker som "vilka prov har jag de närmaste veckorna?".

> **Inofficiellt projekt.** Det här är inte gjort av, godkänt av eller kopplat till Quiculum eller någon skola. Servern använder samma interna JSON-API (`/api/...`) som Quiculums webbsida. Det är odokumenterat och kan ändras eller sluta fungera när som helst. Kolla gärna att din skolas IT-regler tillåter den här typen av verktyg innan du använder det.

## Vad den gör

| Verktyg | Vad det gör |
|---|---|
| `get_schedule(start_date, days)` | Lektioner per dag med tid, sal, lärare och lektionsinfo |
| `get_upcoming_tests(days_ahead)` | Prov och inlämningar från provschemat som gäller dig |
| `get_courses_and_grades()` | Dina kurser med betyg och status, plus meritvärde |
| `get_assessments(course)` | Omdömen per kurs med lärarens kommentar (ofta provresultat) |
| `get_attendance(from_date, to_date)` | Frånvaro totalt och per kurs, i minuter och procent |
| `get_assignments()` | Uppgifter och inlämningar med status |
| `get_messages(limit)` | Dina senaste meddelanden (markeras inte som lästa) |
| `get_notifications(limit)` | Dina senaste notiser |
| `get_teachers()` | Dina lärare och mentorer |
| `get_lunch_menu(start_date, days)` | Skolans lunchmeny |

Alla verktyg läser bara. Inget ändras i Quiculum.

Exempel på frågor: "Vad blir det för lunch imorgon?", "Hur mycket frånvaro har jag i Matte 5?", "Vilka uppgifter har jag inte lämnat in?", "Vad är mitt meritvärde just nu?", "Har jag fått några nya meddelanden?"

Vilka delar som har data beror på hur din skola använder Quiculum. Om till exempel lunchmenyn eller omdömen inte används på din skola blir listorna tomma.

Allt körs lokalt på din dator. Inget skickas någon annanstans än till Quiculum och din skolas Microsoft-inloggning.

## Krav

- Python 3.10 eller senare
- En skola som använder Quiculum med "Logga in med Microsoft" (vanligast)
- Claude-skrivbordsappen (eller en annan MCP-klient)

## 1. Installera

```bash
git clone https://github.com/simonmoren/quiculum-mcp.git
cd quiculum-mcp
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## 2. Ställ in din skola

Servern behöver veta två saker, som du ser i adressfältet när du loggar in på Quiculum:

| Variabel | Exempel | Vad det är |
|---|---|---|
| `QUICULUM_BASE` | `https://jgy.quiculum.se` | Din skolas Quiculum-adress |
| `QUICULUM_SCHOOL` | `wargentin` | Sista delen av inloggningsadressen, t.ex. `https://jgy.quiculum.se/wargentin` |

Valfria:

| Variabel | Standard | Vad det är |
|---|---|---|
| `QUICULUM_LOGIN_TEXT` | `Logga in med Microsoft` | Texten på inloggningsknappen, om din skola har en annan |
| `QUICULUM_PROFILE` | `~/.quiculum-mcp/profile` | Var webbläsarprofilen (med inloggningskakor) sparas |
| `QUICULUM_SHOW` | (av) | Sätt till `1` för att se webbläsarfönstret vid felsökning |

När du testar i terminalen sätter du dem så här (Mac/Linux):

```bash
export QUICULUM_BASE=https://dinskola.quiculum.se
export QUICULUM_SCHOOL=dinskola
```

## 3. Spara inloggningen (en gång)

```bash
python quiculum_mcp.py set-password
```

Du anger skolmejl och lösenord. De sparas i datorns nyckelring (Nyckelhanteraren på Mac, Credential Manager på Windows), aldrig i en fil. När Quiculum-sessionen går ut loggar servern in själv i bakgrunden.

## 4. Testa

```bash
python quiculum_mcp.py test
```

Visar morgondagens schema och prov de närmaste 30 dagarna, och kollar att de andra verktygen svarar. Fungerar det här fungerar det i Claude.

## 5. Koppla till Claude-skrivbordsappen

Öppna Inställningar → Developer → Edit Config och lägg till i `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "quiculum": {
      "command": "/FULL/SÖKVÄG/quiculum-mcp/.venv/bin/python",
      "args": ["/FULL/SÖKVÄG/quiculum-mcp/quiculum_mcp.py"],
      "env": {
        "QUICULUM_BASE": "https://dinskola.quiculum.se",
        "QUICULUM_SCHOOL": "dinskola"
      }
    }
  }
}
```

På Windows är `command` `C:\\...\\quiculum-mcp\\.venv\\Scripts\\python.exe`. Starta om appen.

## Kommandon

| Kommando | Gör |
|---|---|
| `set-password` | Sparar e-post och lösenord i nyckelringen |
| `clear-password` | Tar bort dem |
| `test` | Loggar in och skriver ut schema och prov |
| `login` | Manuell inloggning i synligt fönster (om den automatiska krånglar) |

## Felsökning

- **"Microsoft nekade inloggningen"**: lösenordet har ändrats. Kör `set-password` igen.
- **"Den automatiska inloggningen blev inte klar"**: Microsoft bad om något extra, till exempel tvåstegsverifiering eller lösenordsbyte. Kör `login` och gör steget själv. En skärmbild sparas i `~/.quiculum-mcp/debug.png`; den kan visa personlig info, så dela den inte.
- **Profilen är låst**: Chromium låser profilmappen. Stäng Claude-appen innan du kör `test` eller `login`.
- Profilmappen innehåller inloggningskakor. Dela den inte och lägg den inte i git.

## Licens

MIT, se [LICENSE](LICENSE).
