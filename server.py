"""MCP-Server für Google Kalender und Google Tasks.

Start als MCP-Server (so ruft Claude ihn auf):   python server.py
Einmalige Anmeldung bei Google:                python server.py auth

Zugangsdaten liegen außerhalb des Projekts in ~/.config/gcal-mcp/:
  credentials.json  – OAuth-Client aus der Google Cloud Console (von dir heruntergeladen)
  token.json        – wird bei `auth` erzeugt (enthält den Refresh-Token, geheim halten!)

Wichtig bei stdio-MCP-Servern: stdout gehört dem MCP-Protokoll.
Niemals print() auf stdout im Serverbetrieb – Logs nur auf stderr.
"""

from __future__ import annotations

import sys
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# Nur Termine lesen/schreiben – kein Zugriff auf Kalender-Einstellungen, Freigaben etc.
# Dazu Aufgaben (Google Tasks) lesen/schreiben.
TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
SCOPES = ["https://www.googleapis.com/auth/calendar.events",
          "https://www.googleapis.com/auth/calendar.readonly",
          TASKS_SCOPE]
CONFIG_DIR = Path.home() / ".config" / "gcal-mcp"
CREDENTIALS_FILE = CONFIG_DIR / "credentials.json"
TOKEN_FILE = CONFIG_DIR / "token.json"
# Zwischenspeicher des Termin-Hooks (hooks/upcoming.py) – wird nach jeder Änderung geleert
HOOK_CACHE_FILE = Path.home() / ".cache" / "gcal-mcp" / "upcoming.json"


# ---------------------------------------------------------------------------
# Authentifizierung
# ---------------------------------------------------------------------------

def run_auth_flow() -> None:
    """Öffnet den Browser für die Google-Zustimmung und speichert token.json."""
    if not CREDENTIALS_FILE.exists():
        sys.exit(f"Fehlt: {CREDENTIALS_FILE}\nBitte zuerst den OAuth-Client herunterladen (siehe README).")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    creds = flow.run_local_server(port=0)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json())
    TOKEN_FILE.chmod(0o600)
    print(f"Anmeldung erfolgreich. Token gespeichert in {TOKEN_FILE}")


def load_credentials() -> Credentials:
    """Lädt den gespeicherten Token und erneuert ihn bei Bedarf automatisch."""
    if not TOKEN_FILE.exists():
        raise ToolError(
            "Nicht bei Google angemeldet. Bitte einmalig im Terminal ausführen: "
            f"{sys.executable} {Path(__file__).resolve()} auth"
        )
    # Ohne SCOPES: Es gelten die im Token gespeicherten Berechtigungen. So funktioniert der
    # Kalender auch mit einem älteren Token weiter, dem die Tasks-Berechtigung noch fehlt.
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE))
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:  # z.B. Refresh-Token abgelaufen (7-Tage-Limit im Testmodus)
                raise ToolError(
                    f"Token konnte nicht erneuert werden ({e}). Bitte neu anmelden: "
                    f"{sys.executable} {Path(__file__).resolve()} auth"
                ) from e
            TOKEN_FILE.write_text(creds.to_json())
        else:
            raise ToolError("Token ungültig. Bitte `server.py auth` erneut ausführen.")
    return creds


# Der MCP-Server führt Tools in mehreren Threads aus, die HTTP-Verbindung der Google-Bibliothek
# (httplib2) ist aber nicht threadsicher. Deshalb bekommt jeder Thread seine eigene.
_services = threading.local()
_credentials_lock = threading.Lock()  # nur ein Thread erneuert/schreibt token.json
_tz_cache: dict[str, ZoneInfo] = {}


def calendar():
    if not hasattr(_services, "calendar"):
        with _credentials_lock:
            creds = load_credentials()
        _services.calendar = build("calendar", "v3", credentials=creds, cache_discovery=False)
    return _services.calendar


def tasks():
    if not hasattr(_services, "tasks"):
        with _credentials_lock:
            creds = load_credentials()
        if TASKS_SCOPE not in (creds.scopes or []):
            raise ToolError(
                "Die Berechtigung für Google Tasks fehlt noch. Bitte einmalig im Terminal ausführen: "
                f"{sys.executable} {Path(__file__).resolve()} auth – danach den Server über /mcp neu verbinden."
            )
        _services.tasks = build("tasks", "v1", credentials=creds, cache_discovery=False)
    return _services.tasks


def calendar_tz(calendar_id: str) -> ZoneInfo:
    """Zeitzone des Kalenders (wird für Zeitangaben ohne Zeitzone verwendet)."""
    if calendar_id not in _tz_cache:
        cal = calendar().calendars().get(calendarId=calendar_id).execute()
        _tz_cache[calendar_id] = ZoneInfo(cal.get("timeZone", "Europe/Berlin"))
    return _tz_cache[calendar_id]


# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------

def parse_dt(value: str, tz: ZoneInfo) -> datetime:
    """ISO-8601 parsen; ohne Zeitzone wird die Kalender-Zeitzone angenommen.
    Ein reines Datum ('2026-12-24') wird als 00:00 Uhr interpretiert."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"Ungültige Zeitangabe '{value}' – bitte ISO-8601 verwenden, z.B. 2026-12-22T14:00")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def format_event(ev: dict) -> dict:
    """Reduziert ein Google-Event auf die für Claude relevanten Felder."""
    start, end = ev.get("start", {}), ev.get("end", {})
    out = {
        "id": ev["id"],
        "titel": ev.get("summary", "(ohne Titel)"),
        "start": start.get("dateTime") or start.get("date"),
        "ende": end.get("dateTime") or end.get("date"),
        "ganztägig": "date" in start,
    }
    for key, name in (("location", "ort"), ("description", "beschreibung")):
        if ev.get(key):
            out[name] = ev[key]
    if ev.get("attendees"):
        out["teilnehmer"] = [a.get("email") for a in ev["attendees"]]
    if ev.get("transparency") == "transparent":
        out["blockiert"] = False  # wird als "frei" angezeigt
    if ev.get("recurringEventId"):
        out["wiederkehrend"] = True
    return out


def parse_date(value: str) -> date | None:
    """Reines Datum ('2026-12-24') -> date, sonst (mit Uhrzeit oder ungültig) None."""
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def time_body(start: str, end: str, tz: ZoneInfo) -> tuple[dict, dict]:
    """Start/Ende für die Google-API. Zwei reine Datumsangaben ergeben einen ganztägigen
    Termin (Ende exklusiv), zwei Angaben mit Uhrzeit einen normalen.

    Die jeweils anderen Felder werden auf None gesetzt, damit patch() einen Termin
    zwischen ganztägig und Uhrzeit umstellen kann."""
    s_day, e_day = parse_date(start), parse_date(end)
    if (s_day is None) != (e_day is None):
        # erst parsen, damit ungültige Angaben die passende Meldung bekommen
        parse_dt(start, tz), parse_dt(end, tz)
        raise ToolError("Beginn und Ende müssen beide ein reines Datum (ganztägig) "
                        "oder beide eine Uhrzeit haben.")
    if s_day and e_day:
        if e_day <= s_day:
            raise ToolError("Ende muss nach dem Beginn liegen. Bei ganztägigen Terminen ist das "
                            "Ende exklusiv, also der Tag NACH dem letzten Tag.")
        return tuple({"date": d.isoformat(), "dateTime": None, "timeZone": None}
                     for d in (s_day, e_day))
    s, e = parse_dt(start, tz), parse_dt(end, tz)
    if e <= s:
        raise ToolError("Ende muss nach dem Beginn liegen.")
    return tuple({"dateTime": t.isoformat(), "timeZone": str(tz), "date": None} for t in (s, e))


def moved_times(current: dict, start: str | None, end: str | None) -> tuple[str, str]:
    """Ergänzt beim Verschieben die fehlende Angabe aus dem bestehenden Termin.
    Nur start: Dauer bleibt erhalten. Nur end: Beginn bleibt erhalten."""
    if start and end:
        return start, end
    all_day = "date" in current["start"]
    if (parse_date(start or end) is not None) != all_day:
        raise ToolError(f"Der Termin ist {'ganztägig' if all_day else 'nicht ganztägig'}. "
                        "Zum Umstellen bitte start und end angeben.")
    key, parse = ("date", date.fromisoformat) if all_day else ("dateTime", datetime.fromisoformat)
    old_s, old_e = current["start"][key], current["end"][key]
    if end:
        return old_s, end
    try:
        new_s = parse(start)
    except ValueError:
        raise ToolError(f"Ungültige Zeitangabe '{start}' – bitte ISO-8601 verwenden, z.B. 2026-12-22T14:00")
    return start, (new_s + (parse(old_e) - parse(old_s))).isoformat()


def format_task(task: dict) -> dict:
    """Reduziert eine Google-Aufgabe auf die für Claude relevanten Felder."""
    out = {
        "id": task["id"],
        "titel": task.get("title") or "(ohne Titel)",
        "erledigt": task.get("status") == "completed",
        # Google liefert immer 00:00 UTC – nur das Datum hat eine Bedeutung
        "fällig": task["due"][:10] if task.get("due") else None,
    }
    if task.get("notes"):
        out["notizen"] = task["notes"]
    if task.get("parent"):
        out["unteraufgabe_von"] = task["parent"]
    return out


def due_value(due: str) -> str:
    """Fälligkeitsdatum für die Tasks-API. Uhrzeiten würde Google stillschweigend verwerfen."""
    day = parse_date(due)
    if day is None:
        raise ToolError(f"Ungültiges Fälligkeitsdatum '{due}' – bitte nur ein Datum angeben, "
                        "z.B. 2026-12-22 (Uhrzeiten unterstützt die Google-Tasks-API nicht).")
    return f"{day.isoformat()}T00:00:00.000Z"


def invalidate_hook_cache() -> None:
    """Hook-Cache löschen, damit der Hook beim nächsten Mal frisch bei Google nachfragt."""
    HOOK_CACHE_FILE.unlink(missing_ok=True)


def google_error(e: HttpError) -> ToolError:
    return ToolError(f"Google-API-Fehler {e.status_code}: {e.reason}")


# ---------------------------------------------------------------------------
# MCP-Server und Tools
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="google-calendar",
    instructions=(
        "Zugriff auf den Google Kalender des Nutzers. Vor dem Anlegen oder Verschieben "
        "eines Termins zuerst mit list_events bzw. find_free_slots prüfen, ob die Zeit frei ist. "
        "Zeitangaben im ISO-8601-Format; ohne Zeitzone gilt die Zeitzone des Kalenders. "
        "Außerdem Zugriff auf Google Tasks: Aufgaben (To-dos zum Abhaken) auflisten, anlegen, "
        "ändern, abhaken und in Listen bzw. als Unteraufgaben gruppieren. Aufgaben haben nur ein Fälligkeitsdatum, keine Uhrzeit."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)


@mcp.tool(annotations=READ_ONLY)
def list_calendars() -> list[dict]:
    """Listet alle Kalender des Nutzers mit ID, Name und Zeitzone auf.
    Die ID kann bei den anderen Tools als calendar_id verwendet werden (Standard: 'primary')."""
    try:
        items = calendar().calendarList().list().execute().get("items", [])
    except HttpError as e:
        raise google_error(e) from e
    return [
        {"id": c["id"], "name": c.get("summary"), "zeitzone": c.get("timeZone"),
         "primär": c.get("primary", False), "zugriff": c.get("accessRole")}
        for c in items
    ]


@mcp.tool(annotations=READ_ONLY)
def list_events(start: str, end: str, query: str | None = None,
                calendar_id: str = "primary", max_results: int = 50) -> list[dict]:
    """Listet Termine in einem Zeitraum auf.

    Args:
        start: Beginn des Zeitraums, ISO-8601 (z.B. '2026-12-22' oder '2026-12-22T08:00').
        end: Ende des Zeitraums, ISO-8601 (exklusiv).
        query: Optionaler Suchbegriff (durchsucht Titel, Beschreibung, Ort, Teilnehmer).
        calendar_id: Kalender-ID, Standard 'primary'.
        max_results: Maximale Anzahl Termine (Standard 50).
    """
    try:
        tz = calendar_tz(calendar_id)
        result = calendar().events().list(
            calendarId=calendar_id,
            timeMin=parse_dt(start, tz).isoformat(),
            timeMax=parse_dt(end, tz).isoformat(),
            q=query,
            singleEvents=True,          # Serientermine in Einzeltermine auflösen
            orderBy="startTime",
            maxResults=max_results,
        ).execute()
    except HttpError as e:
        raise google_error(e) from e
    return [format_event(ev) for ev in result.get("items", [])]


@mcp.tool(annotations=READ_ONLY)
def find_free_slots(start: str, end: str, duration_minutes: int,
                    day_start: str = "08:00", day_end: str = "18:00",
                    include_weekends: bool = False,
                    calendar_id: str = "primary") -> list[dict]:
    """Findet freie Zeitfenster von mindestens duration_minutes Länge.

    Berücksichtigt nur die Zeit zwischen day_start und day_end an jedem Tag
    (standardmäßig 08:00–18:00, ohne Wochenende).

    Args:
        start: Beginn des Suchzeitraums, ISO-8601.
        end: Ende des Suchzeitraums, ISO-8601.
        duration_minutes: Benötigte Mindestdauer in Minuten.
        day_start: Frühester Beginn pro Tag, 'HH:MM'.
        day_end: Spätestes Ende pro Tag, 'HH:MM'.
        include_weekends: Auch Samstag/Sonntag durchsuchen.
        calendar_id: Kalender-ID, Standard 'primary'.
    """
    try:
        tz = calendar_tz(calendar_id)
        range_start, range_end = parse_dt(start, tz), parse_dt(end, tz)
        fb = calendar().freebusy().query(body={
            "timeMin": range_start.isoformat(),
            "timeMax": range_end.isoformat(),
            "timeZone": str(tz),
            "items": [{"id": calendar_id}],
        }).execute()
    except HttpError as e:
        raise google_error(e) from e

    busy = sorted(
        (datetime.fromisoformat(b["start"]).astimezone(tz),
         datetime.fromisoformat(b["end"]).astimezone(tz))
        for b in fb["calendars"][calendar_id].get("busy", [])
    )
    need = timedelta(minutes=duration_minutes)
    t_from, t_to = time.fromisoformat(day_start), time.fromisoformat(day_end)

    slots = []
    day: date = range_start.astimezone(tz).date()
    while day <= range_end.astimezone(tz).date():
        if include_weekends or day.weekday() < 5:
            cursor = max(datetime.combine(day, t_from, tz), range_start)
            window_end = min(datetime.combine(day, t_to, tz), range_end)
            for b_start, b_end in busy:
                if b_end <= cursor or b_start >= window_end:
                    continue
                if b_start - cursor >= need:
                    slots.append((cursor, b_start))
                cursor = max(cursor, b_end)
            if window_end - cursor >= need:
                slots.append((cursor, window_end))
        day += timedelta(days=1)

    return [{"start": s.isoformat(), "ende": e.isoformat(),
             "minuten": int((e - s).total_seconds() // 60)} for s, e in slots]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=False, open_world_hint=True))
def create_event(summary: str, start: str, end: str,
                 description: str | None = None, location: str | None = None,
                 busy: bool = True, calendar_id: str = "primary") -> dict:
    """Legt einen neuen Termin an. Vorher prüfen, ob der Zeitraum frei ist.

    Args:
        summary: Titel des Termins.
        start: Beginn, ISO-8601 (z.B. '2026-12-22T14:00'). Reines Datum ('2026-12-22')
               = ganztägiger Termin; dann muss auch end ein reines Datum sein.
        end: Ende, ISO-8601. Bei ganztägigen Terminen EXKLUSIV, also der Tag nach dem
             letzten Tag (11.–15.01. → start '2027-01-11', end '2027-01-16').
        description: Optionale Beschreibung.
        location: Optionaler Ort.
        busy: True (Standard) = Zeit als "beschäftigt" blockieren. False = nicht blockierend
              ("frei"), z.B. für Zeitfenster, Erinnerungen oder Dinge, die irgendwann im
              Zeitraum zu erledigen sind. Freie Termine zählen bei find_free_slots nicht als belegt.
        calendar_id: Kalender-ID, Standard 'primary'.
    """
    try:
        tz = calendar_tz(calendar_id)
        body = {"summary": summary}
        body["start"], body["end"] = time_body(start, end, tz)
        if description:
            body["description"] = description
        if location:
            body["location"] = location
        if not busy:
            body["transparency"] = "transparent"
        ev = calendar().events().insert(calendarId=calendar_id, body=body).execute()
    except HttpError as err:
        raise google_error(err) from err
    invalidate_hook_cache()
    return {"angelegt": format_event(ev), "link": ev.get("htmlLink")}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=True, open_world_hint=True))
def update_event(event_id: str, start: str | None = None, end: str | None = None,
                 summary: str | None = None, description: str | None = None,
                 location: str | None = None, busy: bool | None = None,
                 calendar_id: str = "primary") -> dict:
    """Ändert oder verschiebt einen bestehenden Termin. Nur angegebene Felder werden geändert.

    Zum Verschieben start (und optional end) angeben. Wird nur start angegeben,
    bleibt die bisherige Dauer erhalten. Zum Umstellen zwischen ganztägig und Uhrzeit
    start und end angeben: beide als reines Datum = ganztägig, beide mit Uhrzeit = normal.

    Args:
        event_id: ID des Termins (aus list_events).
        start: Neuer Beginn, ISO-8601 (reines Datum = ganztägig).
        end: Neues Ende, ISO-8601. Bei ganztägigen Terminen exklusiv (Tag nach dem letzten Tag).
        summary: Neuer Titel.
        description: Neue Beschreibung.
        location: Neuer Ort.
        busy: True = als "beschäftigt" blockieren, False = nicht blockierend ("frei").
        calendar_id: Kalender-ID, Standard 'primary'.
    """
    try:
        tz = calendar_tz(calendar_id)
        patch: dict = {}
        if start or end:
            current = calendar().events().get(calendarId=calendar_id, eventId=event_id).execute()
            new_start, new_end = moved_times(current, start, end)
            patch["start"], patch["end"] = time_body(new_start, new_end, tz)
        for key, val in (("summary", summary), ("description", description), ("location", location)):
            if val is not None:
                patch[key] = val
        if busy is not None:
            patch["transparency"] = "opaque" if busy else "transparent"
        if not patch:
            raise ToolError("Nichts zu ändern – keine Felder angegeben.")
        ev = calendar().events().patch(calendarId=calendar_id, eventId=event_id, body=patch).execute()
    except HttpError as err:
        raise google_error(err) from err
    invalidate_hook_cache()
    return {"geändert": format_event(ev), "link": ev.get("htmlLink")}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=True, open_world_hint=True))
def delete_event(event_id: str, calendar_id: str = "primary") -> dict:
    """Löscht einen Termin endgültig. Nur auf ausdrücklichen Wunsch des Nutzers verwenden.

    Bei Serienterminen löscht die ID aus list_events nur dieses eine Vorkommen,
    nicht die ganze Serie. Teilnehmer werden nicht benachrichtigt.

    Args:
        event_id: ID des Termins (aus list_events).
        calendar_id: Kalender-ID, Standard 'primary'.
    """
    try:
        # Vorher lesen, damit die Antwort zeigt, WAS gelöscht wurde
        ev = calendar().events().get(calendarId=calendar_id, eventId=event_id).execute()
        if ev.get("status") == "cancelled":
            raise ToolError("Dieser Termin ist bereits gelöscht.")
        calendar().events().delete(calendarId=calendar_id, eventId=event_id,
                                   sendUpdates="none").execute()
    except HttpError as err:
        raise google_error(err) from err
    invalidate_hook_cache()
    return {"gelöscht": format_event(ev)}


# ---------------------------------------------------------------------------
# Google Tasks
# ---------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY)
def list_task_lists() -> list[dict]:
    """Listet alle Aufgabenlisten (Google Tasks) mit ID und Name auf.
    Die ID kann bei den anderen Aufgaben-Tools als task_list_id verwendet werden
    (Standard: '@default' = Hauptliste)."""
    try:
        items = tasks().tasklists().list(maxResults=100).execute().get("items", [])
    except HttpError as e:
        raise google_error(e) from e
    return [{"id": t["id"], "name": t.get("title")} for t in items]


@mcp.tool(annotations=READ_ONLY)
def list_tasks(task_list_id: str = "@default", include_completed: bool = False,
               due_from: str | None = None, due_until: str | None = None) -> list[dict]:
    """Listet Aufgaben einer Liste auf, sortiert nach Fälligkeit (ohne Datum zuletzt).

    Args:
        task_list_id: ID der Aufgabenliste, Standard '@default'.
        include_completed: Auch erledigte Aufgaben anzeigen.
        due_from: Nur Aufgaben, die ab diesem Datum fällig sind ('2026-12-22', einschließlich).
        due_until: Nur Aufgaben, die bis zu diesem Datum fällig sind (einschließlich).
            Mit due_from/due_until entfallen Aufgaben ohne Fälligkeitsdatum.
    """
    lo = due_value(due_from)[:10] if due_from else None
    hi = due_value(due_until)[:10] if due_until else None
    items, page = [], None
    try:
        while True:
            result = tasks().tasks().list(
                tasklist=task_list_id, maxResults=100, pageToken=page,
                showCompleted=include_completed,
                showHidden=include_completed,  # in der Google-App abgehakte gelten als "hidden"
            ).execute()
            items += result.get("items", [])
            page = result.get("nextPageToken")
            if not page:
                break
    except HttpError as e:
        raise google_error(e) from e
    out = [format_task(t) for t in items]
    if lo or hi:
        out = [t for t in out if t["fällig"]
               and (not lo or t["fällig"] >= lo) and (not hi or t["fällig"] <= hi)]
    return sorted(out, key=lambda t: t["fällig"] or "9999")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=False, open_world_hint=True))
def create_task_list(title: str) -> dict:
    """Legt eine neue Aufgabenliste (Gruppe) an. Vorher mit list_task_lists prüfen,
    ob es sie schon gibt – Google erlaubt mehrere Listen mit gleichem Namen.

    Args:
        title: Name der Liste.
    """
    try:
        new = tasks().tasklists().insert(body={"title": title}).execute()
    except HttpError as e:
        raise google_error(e) from e
    return {"angelegt": {"id": new["id"], "name": new.get("title")}}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=False, open_world_hint=True))
def create_task(title: str, due: str | None = None, notes: str | None = None,
                parent_id: str | None = None, task_list_id: str = "@default") -> dict:
    """Legt eine neue Aufgabe in Google Tasks an.

    Args:
        title: Titel der Aufgabe.
        due: Optionales Fälligkeitsdatum, nur Datum ('2026-12-22'). Eine Uhrzeit ist nicht
             möglich; eine gewünschte Uhrzeit ggf. in title oder notes schreiben.
        notes: Optionale Notizen.
        parent_id: Optional: ID der Aufgabe, unter der die neue als Unteraufgabe angelegt wird.
        task_list_id: ID der Aufgabenliste, Standard '@default'.
    """
    body = {"title": title}
    if due:
        body["due"] = due_value(due)
    if notes:
        body["notes"] = notes
    try:
        task = tasks().tasks().insert(tasklist=task_list_id, parent=parent_id, body=body).execute()
    except HttpError as e:
        raise google_error(e) from e
    return {"angelegt": format_task(task)}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=True, open_world_hint=True))
def update_task(task_id: str, title: str | None = None, due: str | None = None,
                notes: str | None = None, completed: bool | None = None,
                task_list_id: str = "@default") -> dict:
    """Ändert eine Aufgabe oder hakt sie ab. Nur angegebene Felder werden geändert.

    Args:
        task_id: ID der Aufgabe (aus list_tasks).
        title: Neuer Titel.
        due: Neues Fälligkeitsdatum, nur Datum ('2026-12-22'). Leerer Text '' entfernt es.
        notes: Neue Notizen (ersetzt die bisherigen).
        completed: True = abhaken, False = wieder öffnen.
        task_list_id: ID der Aufgabenliste, in der die Aufgabe liegt, Standard '@default'.
    """
    patch: dict = {}
    if title is not None:
        patch["title"] = title
    if due is not None:
        patch["due"] = due_value(due) if due else None
    if notes is not None:
        patch["notes"] = notes
    if completed is not None:
        patch["status"] = "completed" if completed else "needsAction"
        if not completed:
            patch["completed"] = None
    if not patch:
        raise ToolError("Nichts zu ändern – keine Felder angegeben.")
    try:
        task = tasks().tasks().patch(tasklist=task_list_id, task=task_id, body=patch).execute()
    except HttpError as e:
        raise google_error(e) from e
    return {"geändert": format_task(task)}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                      idempotent_hint=True, open_world_hint=True))
def move_task(task_id: str, to_list_id: str | None = None, parent_id: str | None = None,
              task_list_id: str = "@default") -> dict:
    """Verschiebt eine Aufgabe in eine andere Liste und/oder unter eine andere Aufgabe.

    Ohne parent_id landet die Aufgabe auf der obersten Ebene; eine Unteraufgabe wird so
    wieder eigenständig. Google erlaubt nur eine Ebene Unteraufgaben. Wiederkehrende
    Aufgaben lassen sich nicht zwischen Listen verschieben.

    Args:
        task_id: ID der Aufgabe (aus list_tasks).
        to_list_id: ID der Zielliste. Ohne Angabe bleibt die Aufgabe in ihrer Liste.
        parent_id: ID der übergeordneten Aufgabe (muss in der Zielliste liegen).
        task_list_id: ID der Liste, in der die Aufgabe jetzt liegt, Standard '@default'.
    """
    try:
        task = tasks().tasks().move(tasklist=task_list_id, task=task_id, parent=parent_id,
                                    destinationTasklist=to_list_id).execute()
    except HttpError as e:
        raise google_error(e) from e
    return {"verschoben": format_task(task)}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        run_auth_flow()
    else:
        mcp.run()  # stdio-Transport
