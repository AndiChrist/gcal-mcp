# gcal-mcp – Google Kalender und Tasks als MCP-Server

Ein kleiner MCP-Server, über den Claude deinen Google Kalender lesen und Termine
anlegen bzw. verschieben kann – dazu Aufgaben in Google Tasks. Gebaut mit dem offiziellen Python-SDK `mcp` (v2, `MCPServer`).

## Tools

| Tool | Was es tut | Schreibt? |
|---|---|---|
| `list_calendars` | Alle Kalender mit ID und Zeitzone | nein |
| `list_events` | Termine in einem Zeitraum (optional mit Suchbegriff) | nein |
| `find_free_slots` | Freie Zeitfenster einer Mindestdauer (Standard 08–18 Uhr, Mo–Fr) | nein |
| `create_event` | Neuer Termin (optional `busy=false` = nicht blockierend; reines Datum = ganztägig, Ende exklusiv) | **ja** |
| `update_event` | Termin ändern / verschieben (Dauer bleibt erhalten, wenn nur `start` angegeben; Umstellen ganztägig ↔ Uhrzeit mit `start` und `end`) | **ja** |
| `delete_event` | Termin löschen (bei Serien nur das eine Vorkommen) | **ja** |
| `list_task_lists` | Alle Aufgabenlisten mit ID | nein |
| `list_tasks` | Aufgaben einer Liste (optional nach Fälligkeit gefiltert, auch erledigte) | nein |
| `create_task_list` | Neue Aufgabenliste (Gruppe) | **ja** |
| `create_task` | Neue Aufgabe (optional mit Fälligkeitsdatum, Notizen und als Unteraufgabe) | **ja** |
| `update_task` | Aufgabe ändern, abhaken oder wieder öffnen | **ja** |
| `move_task` | Aufgabe in eine andere Liste oder unter eine andere Aufgabe verschieben | **ja** |

Die Google-Tasks-API kennt nur ein Fälligkeits**datum** (keine Uhrzeit) und keine Wiederholungen.

`delete_event` bewusst NICHT in die Dauerfreigabe aufnehmen – Löschen soll immer nachfragen.

---

## Einrichtung

### 1. Google Cloud: Projekt und API (einmalig, ca. 10 Minuten)

1. <https://console.cloud.google.com/> öffnen → oben Projektauswahl → **Neues Projekt**, z.B. `gcal-mcp`.
2. **APIs & Dienste → Bibliothek** → „Google Calendar API“ suchen → **Aktivieren**.
   Dasselbe für die „Google Tasks API“.
3. **APIs & Dienste → OAuth-Zustimmungsbildschirm** (heißt teils „Google Auth Platform“):
   - Nutzertyp **Extern**, App-Name z.B. `gcal-mcp`, deine E-Mail als Support- und Entwickler-Kontakt.
   - Unter **Zielgruppe / Testnutzer** deine eigene Google-Adresse hinzufügen.
4. **APIs & Dienste → Anmeldedaten → Anmeldedaten erstellen → OAuth-Client-ID**
   - Anwendungstyp: **Desktop-App**, Name beliebig.
   - JSON herunterladen und speichern als:
     ```
     ~/.config/gcal-mcp/credentials.json
     ```
     ```bash
     mkdir -p ~/.config/gcal-mcp && chmod 700 ~/.config/gcal-mcp
     mv ~/Downloads/client_secret_*.json ~/.config/gcal-mcp/credentials.json
     ```

> **7-Tage-Falle:** Solange die App im Status *Testing* ist, verfällt der Refresh-Token nach
> 7 Tagen und du musst `auth` erneut ausführen. Abhilfe: im Zustimmungsbildschirm
> **App veröffentlichen** („In Produktion“). Für den Eigengebrauch ist keine Prüfung durch
> Google nötig – du bekommst beim Anmelden lediglich die Warnung „Google hat diese App nicht
> überprüft“ → *Erweitert* → *Weiter zu gcal-mcp*.

### 2. Anmelden (einmalig)

```bash
cd ~/Projekte/KI/gcal-mcp
.venv/bin/python server.py auth
```

Der Browser öffnet sich, du stimmst zu, danach liegt `~/.config/gcal-mcp/token.json` da.
Der Server erneuert den Zugriffstoken ab dann selbst.

Kommt eine Berechtigung dazu (z.B. Google Tasks), `auth` erneut ausführen und den Server in
Claude Code über `/mcp` neu verbinden. Bis dahin funktioniert der Kalender mit dem alten Token weiter.

### 3. Bei Claude Code registrieren

```bash
claude mcp add --scope user google-calendar -- \
  ~/Projekte/KI/gcal-mcp/.venv/bin/python ~/Projekte/KI/gcal-mcp/server.py
```

`--scope user` = in allen Projekten verfügbar. Prüfen mit `claude mcp list` oder in
Claude Code mit `/mcp`.

### 4. Berechtigungen (empfohlen)

Lese-Tools dauerhaft erlauben, schreibende Tools weiter einzeln bestätigen – in
`~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__google-calendar__list_calendars",
      "mcp__google-calendar__list_events",
      "mcp__google-calendar__find_free_slots",
      "mcp__google-calendar__list_task_lists",
      "mcp__google-calendar__list_tasks"
    ]
  }
}
```

---

## Wie es funktioniert (zum Lernen)

- **Transport stdio:** Claude Code startet `server.py` als Unterprozess und spricht über
  stdin/stdout JSON-RPC mit ihm. Deshalb darf der Server im Betrieb **nie auf stdout
  schreiben** (kein `print`) – das würde das Protokoll zerstören. Logs gehen nach stderr.
- **Tools = Python-Funktionen:** `@mcp.tool()` macht aus einer Funktion ein Tool.
  Name, Docstring und Typ-Hinweise werden automatisch zum Tool-Schema, das Claude sieht.
  **Der Docstring ist die Bedienungsanleitung für die KI** – je klarer, desto besser die Nutzung.
- **Annotations** (`read_only_hint`, `destructive_hint`) sagen dem Client, ob ein Tool
  etwas verändert.
- **Fehler:** `raise ToolError("…")` schickt die Meldung an Claude. Andere Exceptions
  werden im SDK v2 absichtlich verschluckt (nur „Error executing tool …“), damit keine
  internen Details nach außen gehen.
- **OAuth:** `credentials.json` identifiziert *die App*, `token.json` enthält *deine*
  Zustimmung (Refresh-Token). Wer `token.json` hat, kann deine Termine und Aufgaben lesen und ändern –
  also wie ein Passwort behandeln. Zugriff entziehen: <https://myaccount.google.com/permissions>.

### Manuell testen

Mit dem MCP Inspector (braucht Node.js) kannst du die Tools ohne Claude ausprobieren:

```bash
npx @modelcontextprotocol/inspector ~/Projekte/KI/gcal-mcp/.venv/bin/python ~/Projekte/KI/gcal-mcp/server.py
```

---

## Bonus: Termin-Hinweis per Hook

`hooks/upcoming.py` ist ein Claude-Code-**Hook** (kein MCP!). Claude Code führt ihn bei jeder
Nachricht aus (`UserPromptSubmit`). Steht in den nächsten 30 Minuten ein Termin an oder läuft
gerade einer, bekommt Claude einen Hinweis als Zusatzkontext und erwähnt ihn in der Antwort.

- **MCP vs. Hook:** MCP-Tools ruft Claude *auf Wunsch* auf (Pull). Ein Hook läuft *automatisch*
  bei einem Ereignis und kann Claude Infos zuschieben (Push) – ganz ohne dass Claude fragt.
- Google-Abfragen werden 5 Minuten zwischengespeichert (`~/.cache/gcal-mcp/upcoming.json`).
  Die schreibenden MCP-Tools (`create_event`, `update_event`, `delete_event`) leeren diesen
  Cache, damit Änderungen sofort beim nächsten Hook-Lauf sichtbar sind.
- Ganztägige Termine werden ignoriert; nur der Hauptkalender wird geprüft.
- Fehler blockieren nie die Eingabe (Exit-Code immer 0).
- Einstellungen (`LOOKAHEAD`, `CACHE_TTL`) oben im Skript.

Eingetragen in `~/.claude/settings.json`:

```json
"hooks": {
  "UserPromptSubmit": [{
    "hooks": [{
      "type": "command",
      "command": "~/Projekte/KI/gcal-mcp/.venv/bin/python ~/Projekte/KI/gcal-mcp/hooks/upcoming.py",
      "timeout": 10
    }]
  }]
}
```

Testen: `echo '{}' | .venv/bin/python hooks/upcoming.py` – Ausgabe nur, wenn ein Termin ansteht.
Verwalten/abschalten: in Claude Code `/hooks`.

### Neu aufsetzen

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```
