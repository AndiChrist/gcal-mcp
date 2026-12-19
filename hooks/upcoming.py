"""Claude-Code-Hook (UserPromptSubmit): Termine der nächsten 30 Minuten einblenden.

Läuft bei jeder Nachricht des Nutzers. Steht in Kürze ein Termin an (oder läuft gerade),
wird ein Hinweis als zusätzlicher Kontext an Claude übergeben.

Damit der Hook die Eingabe nicht spürbar verzögert:
  - Die Google-Abfrage wird 5 Minuten zwischengespeichert (~/.cache/gcal-mcp/upcoming.json).
  - Google-Bibliotheken werden nur geladen, wenn der Cache veraltet ist.
  - Jeder Fehler wird verschluckt: Ein Kalender-Problem darf nie deine Eingabe blockieren.

Manuell testen:  echo '{}' | .venv/bin/python hooks/upcoming.py
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

LOOKAHEAD = timedelta(minutes=30)   # wie weit vorausgeschaut wird
FETCH_WINDOW = timedelta(hours=2)   # was beim Abruf geholt wird (Puffer für den Cache)
CACHE_TTL = 300                     # Sekunden
CACHE_FILE = Path.home() / ".cache" / "gcal-mcp" / "upcoming.json"  # = server.HOOK_CACHE_FILE


def fetch_events() -> list[dict]:
    """Holt Termine von jetzt bis jetzt+FETCH_WINDOW aus dem Hauptkalender."""
    # Wiederverwendung von Anmeldung und Formatierung aus dem MCP-Server
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from googleapiclient.discovery import build
    import server

    service = build("calendar", "v3", credentials=server.load_credentials(), cache_discovery=False)
    now = datetime.now().astimezone()
    items = service.events().list(
        calendarId="primary",
        timeMin=now.isoformat(),               # liefert auch Termine, die gerade laufen
        timeMax=(now + FETCH_WINDOW).isoformat(),
        singleEvents=True,
        orderBy="startTime",
    ).execute().get("items", [])
    events = [server.format_event(ev) for ev in items]
    return [e for e in events if not e["ganztägig"]]  # Urlaub, Geburtstage etc. ignorieren


def load_events() -> list[dict]:
    try:
        cache = json.loads(CACHE_FILE.read_text())
        if time.time() - cache["fetched_at"] < CACHE_TTL:
            return cache["events"]
    except (OSError, ValueError, KeyError):
        pass
    events = fetch_events()
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps({"fetched_at": time.time(), "events": events}))
    return events


def main() -> None:
    now = datetime.now().astimezone()
    lines = []
    for ev in load_events():
        start, end = datetime.fromisoformat(ev["start"]), datetime.fromisoformat(ev["ende"])
        ort = f" ({ev['ort']})" if ev.get("ort") else ""
        if start <= now < end:
            lines.append(f"- LÄUFT GERADE seit {start:%H:%M} (bis {end:%H:%M}): {ev['titel']}{ort}")
        elif now < start <= now + LOOKAHEAD:
            minutes = int((start - now).total_seconds() // 60)
            lines.append(f"- in {minutes} Min. um {start:%H:%M}: {ev['titel']}{ort}")
    if not lines:
        return  # nichts ausgeben = kein zusätzlicher Kontext

    context = (
        f"⏰ Kalender-Hinweis (Stand {now:%H:%M}): Der Nutzer hat in Kürze einen Termin:\n"
        + "\n".join(lines)
        + "\nWeise den Nutzer zu Beginn deiner Antwort kurz darauf hin."
    )
    print(json.dumps({
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}
    }))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # nie die Eingabe blockieren – nur auf stderr melden
        print(f"gcal-mcp hook: {e}", file=sys.stderr)
    sys.exit(0)
