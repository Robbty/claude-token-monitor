# CLAUDE.md — Arbeitsanleitung für dieses Projekt

Diese Datei wird beim Start von Claude Code in diesem Verzeichnis automatisch
geladen. Sie fasst zusammen, was du brauchst, um hier produktiv weiterzuarbeiten.

## Was ist das?

**claude-token-monitor** — ein Tool, das die Token-/Kontext-Auslastung
laufender **Claude-Code**-Sessions sichtbar macht. Geschwister-Tool zu
[`codex-token-monitor`](https://github.com/Robbty/codex-token-monitor) (gleiche
Struktur/CLI, nur für Claude Code statt Codex). Zwei Komponenten:

1. **`claude-tokens`** (Rust-CLI, `src/`) — liest die Session-JSONL-Dateien
   unter `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl`, die Claude Code
   sowieso schreibt, und gibt Token-/Kontext-Stand auf stdout aus (KEY=VALUE
   oder JSON). Subcommand `claude-tokens plan` für kontoseitige Rate-Limits.
2. **Display-App** (`display/`) — Python-stdlib-Server + Chromium-`--app`-
   Fenster, das die Sessions als Karten mit Auslastungs-Balken visualisiert,
   plus optionalem Plan-Widget.

Das Tool ruft Claude Code **nie** selbst auf — es liest nur dessen Datei-Output
(und für `plan` den OAuth-Token aus `~/.claude/.credentials.json`).

## Repo-Struktur

```
src/
  main.rs        CLI (clap), Single- + Multi-Session-Orchestrierung (Threads + mpsc)
  locate.rs      Session-Auswahl: Selector { ThreadId, Cwd, MostRecent, All }; cwd↔Slug-Encoding
  models.rs      Modell→Kontextfenster-Mapping (alle 4.x = 1M) + empirische Selbstkorrektur
  proc.rs        Prozessbasierte Aktiv-Erkennung (exe …/claude/versions/ + K-neueste Dateien)
  tail.rs        JSONL-Tailing (poll-basiert, kein notify)
  protocol.rs    schmale serde-Mirrors der Claude-JSONL (#[serde(other)]-Catch-All)
  state.rs       TokenState-Aggregation (per-Turn-Summen, compact_count, model, …)
  render.rs      KV- und JSON-Ausgabe
  plan.rs        `plan`-Subcommand: liest .credentials.json, ruft oauth/usage, Exit-Codes
display/
  launcher.sh          startet server.py + Chromium-App-Fenster (Default-Port 8766)
  install-desktop.sh   erzeugt .desktop-Launcher + Desktop-Icon
  server.py            HTTP/SSE-Bridge, spawnt claude-tokens, normalisiert /plan, /open-dir /focus-terminal /copy
  index.html
  help.html            eigenständiges Hilfe-Fenster (rendert README via marked.js)
  chats.html           eigenständiges „Letzte Chats"-Fenster (Tabelle + Verlaufs-Detail)
  static/{app.css,app.js,marked.min.js}
  icon.svg / icon.png  App-Icon
  README.md            UI-Bedienung (wird im 📖-Fenster gerendert)
scripts/build.sh       baut gnu+musl + stagt target/release/bundle/ (+ optional Tarball)
README.md              Projekt-README (CLI-Doku)
HANDOFF.md             Ursprungs-Auftrag des Vorgänger-Chats
```

Datenquelle (read-only): `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl`.
Encoding-Regel: **jedes nicht-alphanumerische Zeichen** im cwd wird zu `-`
(`/home/peter/.codex` → `-home-peter--codex`,
`/home/peter/nc_peter` → `-home-peter-nc-peter` — auch `_`!).

## Build / Test / Release

```bash
# CLI bauen
cargo build --release                                    # gnu, target/release/claude-tokens
cargo build --release --target x86_64-unknown-linux-musl # statisch (braucht musl-tools)

# Komplett-Bundle + Tarball (bevorzugtes Distributions-Artefakt)
./scripts/build.sh --tarball

# Lokal installieren
install -m 755 target/release/claude-tokens ~/.local/bin/claude-tokens

# Syntax-Checks (es gibt KEINE cargo #[test]s — nur manuelle Verifikation)
node --check display/static/app.js
python3 -m py_compile display/server.py

# Display lokal testen (ohne Browser, nur Server-Endpunkte)
python3 display/server.py --port 18999 --claude-tokens-bin target/release/claude-tokens &
curl -s http://127.0.0.1:18999/readme | head -1
```

Verifikation des CLI gegen echte Daten: `claude-tokens --all --json | jq` oder
gegen eine bestimmte Session `claude-tokens --thread <uuid>`.

## Claude-Spezifika (verifiziert — wichtig, weicht teils vom HANDOFF.md ab)

- **Kontextfenster = 1.000.000** für Opus/Sonnet **und Haiku** 4.x (nicht 200k
  wie im Handoff angenommen). Empirisch: eine Opus-Session hielt 643k gecachte
  Token ohne Auto-Compaction; eine Haiku-4-5-Session mit 188,8k Kontext zeigte
  in Claude Code selbst 19 % (= /1M), nicht 94 % (= /200k). Mapping in
  `src/models.rs`, Default 1M. Zusätzlich **Selbstkorrektur**: übersteigt der
  beobachtete Kontext das angenommene Fenster (harte Untergrenze — der Prompt
  kann das echte Fenster nie überschreiten), wird auf die nächste plausible
  Fenstergröße hochgestuft (`context_window_at_least`); nie >100 %-Balken.
- **Compaction** = `system`-Event mit `subtype == "compact_boundary"` (Auto am
  Limit **oder** manuelles `/compact`). Kein Heuristik-Detektor nötig.
- **Aktiv-Erkennung ist prozessbasiert**, nicht handle-basiert: Claude Code hält
  die Datei **nicht** dauerhaft offen. Eine Session ist live, wenn `claude`-
  Prozesse in ihrem cwd laufen UND sie unter den K neuesten `.jsonl` des Projekts
  ist (K = Prozess-Anzahl in dem cwd → mehrere Instanzen bleiben sichtbar).
  Prozess-Erkennung über den **exe-Pfad** — `…/claude/versions/…` (alter
  nativer Installer) **oder** `…@anthropic-ai/claude-code/…` (npm-Layout seit
  dem Update vom 2026-07-23, exe heißt dort `claude.exe`) —, NICHT über
  `comm` — `comm` ist je nach Start „claude" oder die Version (z. B. „2.1.186",
  etwa bei `claude --resume`). Siehe `src/proc.rs`.
- **Session-Register `~/.claude/sessions/<pid>.json`** (2026-09-17, verifiziert
  gegen 2.1.274): Claude Code schreibt pro laufendem Prozess `pid`,
  `sessionId`, `cwd`, `procStart` (= Feld 22 von `/proc/<pid>/stat`, schützt
  vor PID-Wiederverwendung), `status` … und zieht `sessionId` bei
  Session-Wechsel (`/resume`, `/clear`) nach. Das ist die **exakte**
  PID↔Session-Zuordnung und hat Vorrang vor der cwd-Heuristik — in
  `src/proc.rs` (`ProcSnapshot`) und gespiegelt in server.py (`_ClaudeProcs`):
  registrierte Session = live; ein registrierter Prozess leiht KEINER anderen
  Session Leben und nimmt nicht am K-neueste-Ranking teil (sonst belebt eine
  frische, noch transkriptlose Session in `projekt/sub` eine beendete Session
  von `projekt`). Die K-neueste-Heuristik gilt nur noch für Prozesse ohne
  Register-Eintrag. Die `.key`-Dateien daneben nie lesen (Peer-Token).
- **`<synthetic>`-Assistant-Events** (Interrupts/Fehler) tragen Null-Usage und
  werden ignoriert, sonst würde `tokens_in_context` auf 0 zurückspringen.
- **Worker = Subagent-Transkripte** unter
  `projects/<slug>/<session-uuid>/subagents/agent-<hex>.jsonl` (Agent-Tool/
  Workflows). Gleiches Record-Format, aber **alle** Records tragen
  `isSidechain: true` (Meta-/Detail-Extraktion in server.py muss das für
  Worker-Dateien erlauben, sonst bleiben sie leer). CLI markiert sie mit
  `is_worker=true` + `parent_session_id` (aus dem Pfad abgeleitet).
  Liveness: Parent-Session lebt UND Datei-mtime < 120 s
  (`WORKER_FRESH_SECS` in proc.rs = `WORKER_FRESH_SEC` in server.py) —
  ein fertiger Worker schreibt nie wieder.
- **Plan-Endpoint:** `GET https://api.anthropic.com/api/oauth/usage` mit
  `Authorization: Bearer`, `anthropic-beta: oauth-2025-04-20`,
  `anthropic-version: 2023-06-01`. Token aus `~/.claude/.credentials.json`
  → `claudeAiOauth.accessToken`. Kein Cloudflare (anders als claude.ai). Antwort:
  `five_hour`/`seven_day` (+ nullable `seven_day_*`/Codename-Töpfe) + `extra_usage`;
  `resets_at` ist ISO-8601. server.py normalisiert das fürs Widget.
- **Frische-Zustände im Display:** server.py schickt die Datei-mtime
  (`last_modified`); der Client zeigt damit das echte Daten-Alter und markiert
  Daten > 10 min (Sweeper aktualisiert mtime alle 3 s) am Timer als „· wartet"
  (gelb; Balken bleibt hell). Schwellen
  `STALE_AFTER_MS`/`SETTLE_MS`
  in `app.js`. Plan-Widget hat eine Lade-Karenz, damit am Start nicht „kein Plan"
  flackert.

## Konventionen

- **`target/` ist gitignored** und bleibt es. Niemals Binaries committen —
  Distribution ausschließlich über `scripts/build.sh` / Release-Assets.
- **Nie `git add -A` / `git add .`** — sonst landen `__pycache__/`, Screenshots
  (`*.png`) oder `.playwright-mcp/` im Repo. Immer spezifische Pfade adden.
  (`.gitignore` deckt diese ab, aber Vorsicht bleibt geboten.)
- **Release-Builds mit Pfad-Remap** (sonst leakt `/home/peter` in Panic-Pfade);
  `scripts/build.sh` macht das automatisch via `RUSTFLAGS=--remap-path-prefix …`.
- **Display-Assets** liegen unter `display/static/`. `index.html`/`help.html`
  laden `/static/...`.
- **Geschwister-Parität:** Default-Port **8766** (Codex: 8765), damit beide
  Tools parallel laufen. Feldnamen/CLI-Flags möglichst deckungsgleich zu Codex.

## Gelernte Klippen (nicht nochmal hineintappen)

1. CSS-Spezifität: `.modal.hidden { display:none }` / `.plan.hidden { display:none }`
   statt nur `.hidden`, wenn `.hidden` vor `.modal{display:flex}` in der Datei steht.
2. `pgrep/pkill -f 'server.py'` matcht die eigene Kommandozeile und killt die
   eigene Shell (Exit 143/144) — Test-Server lieber per Port stoppen
   (`fuser -k 8766/tcp`).
3. Kontextfenster NICHT auf 200k hardcoden (siehe oben, real 1M) — sonst zeigen
   Karten „>100%".
4. Karten-Sortierung primär nach `compact_count`, sekundär `percent_used` — sonst
   springt eine Session nach Auto-Compact unerwartet weg.
5. Plan-Subprocess-Output strikt prüfen: leerer stdout = wahrscheinlich veraltetes
   Binary ohne `plan`-Subcommand (`binary_outdated`), nicht „erfolgreich leer".

## Aktueller Stand & offene Punkte

v0.1.0: CLI (inkl. `plan`) + Display-App fertig und verifiziert. Am 2026-07-09
dazugekommen (alles im Initial-Commit, live getestet):

- **🕘 „Letzte Chats"** (`display/chats.html` + Routen `/chats`, `/chats-data`,
  `/chat-detail` in server.py): Tabelle der zuletzt aktiven Chats aller
  Projekte. Titel aus dem `ai-title`-Record der Session-JSONL (steht in den
  ersten ~10 Zeilen → Head-Read; Fallback: erste echte User-Message).
  Zeilen-Klick = kondensierter Verlauf (Tail-Read) + `claude --resume`-Kopierknopf.
  Sortierbar per Spaltenkopf (Verzeichnis/Wann; Default: Verzeichnis),
  Schalter „Aktive zuerst" (bei Verzeichnis-Sortierung rücken ganze
  Verzeichnisse mit aktivem Chat hoch) und „Worker" (listet Subagenten mit
  ⚙-Badge; Verlauf zeigt „Auftrag"/„Worker", kein resume-Knopf). Settings
  `chats.{per_dir,total,active_first,show_workers}` (Default 3/10/aus/aus).
  🗑-Spalte pro Zeile löscht die Session-Datei nach Inline-Bestätigung
  („Löschen? Ja/✕") via `POST /chat-delete`; laufende Sessions sind geschützt
  (Knopf deaktiviert, Server antwortet 409), sid-Validierung wie `/chat-detail`
  (`_SID_RE` erlaubt auch `agent-<hex>`-Worker-IDs).
- **Favoriten in „Letzte Chats"** (2026-07-13): ★-Spalte pro Zeile
  (`POST /chat-favorite`, persistiert als `chats.favorites`) + Schalter
  „Nur ★" (`chats.only_favorites`). Favoriten stehen client-seitig immer
  zuoberst (vor „Aktive zuerst" und der Spalten-Sortierung) und sind in
  `_list_recent_chats` von den per_dir/total-Limits ausgenommen (eigene
  Kandidaten-Liste, zählen nicht gegen die Plätze); Worker-Favoriten bleiben
  auch bei ausgeschaltetem Worker-Schalter sichtbar. `/chat-delete` räumt
  den Favoriten-Eintrag mit ab.
- **Eigene Chat-Namen in „Letzte Chats"** (2026-07-13): ✎-Knopf in der
  Thema-Spalte (erscheint beim Zeilen-Hover) öffnet ein Inline-Eingabefeld;
  `POST /chat-rename` persistiert den Namen als `chats.names` (sid → Name,
  max. 120 Zeichen / 200 Einträge). Der eigene Name ersetzt den
  automatischen Titel in der Spalte (gepunktet unterstrichen), der
  automatische Titel wandert in den Tooltip. Leerer Name = zurück zum
  automatischen Titel; `/chat-delete` räumt den Namens-Eintrag mit ab.
- **🔍 Suche in „Letzte Chats"** (2026-10-15): Suchfeld unter den Schaltern,
  `POST /chat-search` mit `{query, sids}`. Durchsucht werden NUR die gelisteten
  Chats (der Client schickt ihre sids, sid-Validierung wie `/chat-detail`,
  Pfade per EINEM Durchlauf `_session_paths_for_sids`), diese aber komplett
  (Datei zeilenweise gestreamt). Gesucht wird, was der Verlauf zeigt
  (`_chat_message`, gemeinsam mit `_extract_chat_detail`): getippte
  User-Prompts + Assistant-Text, keine Tool-Ausgaben; dazu Titel + eigener
  Name. **Suchausdruck** (`_parse_query`, rekursiver Abstieg): Wörter,
  `"Wortfolge"`, AND/OR/NOT bzw. UND/ODER/NICHT nur in Großbuchstaben,
  Klammern; Nebeneinander = AND, AND bindet stärker als OR. Ausgewertet wird
  **je Chat** (`_eval_query`: Begriff vorhanden = in irgendeiner Nachricht
  oder im Titel). Syntaxfehler → 400 mit deutschem `error`-Text, den der
  Client anzeigt. Vorfilter `term in line.lower()` vor dem JSON-Parsen —
  geht, weil Claude Code Nicht-ASCII unescaped schreibt; bei `"`/`\`/
  Steuerzeichen in einem Begriff entfällt er. Cache je (Datei, Begriff) über
  (mtime, size) → Verfeinern scannt nur neue Begriffe. Antwort: `terms`
  (nicht verneinte Begriffe, zum Hervorheben) + je passendem Chat `hits`
  (Nachrichten mit einem solchen Begriff), `snippets` (erste Fundstelle je
  Begriff, aufgefüllt auf 3), `in_title`. Der Parser-Block ist im
  codex-token-monitor identisch — Änderungen dort spiegeln. Client markiert
  statt zu filtern (`tr.row.hit`/`.nohit`); Schalter „Nur Treffer"
  (`chats.only_hits`) filtert stattdessen (nur in `rerender`, Trefferzahl
  zählt weiter über alle); `<mark>` nur in passenden Chats. Scrollt zum ersten Treffer,
  Enter = nächster Treffer, aufgeklappter Verlauf zeigt die Fundstellen und
  bleibt beim Neu-Rendern offen (`expandedSid`).
- **Verlauf = letzte N Textzeilen** (2026-10-15, `chats.detail_lines`,
  Default 50, Feld „Letzte Zeilen“ im Verlaufskopf, `/chat-detail?lines=N`):
  `_last_lines` nimmt die Nachrichten vom Ende, bis N Zeilen voll sind, und
  zeigt sie UNGEKÜRZT (früher: 20 Nachrichten à 400 Zeichen → das Ende einer
  langen Schlussantwort, oft der Handover-Pfad, fehlte); nur die älteste
  wird vorn gekürzt (`cut_head`). Der Tail-Read wächst ×4 bis
  `CHAT_DETAIL_TAIL_MAX_BYTES` (8 MB), wenn Tool-Ausgaben die Nachrichten
  auseinanderziehen. „Nur Treffer“ ist seit demselben Tag Default an.
- **Worker-Toggle im Hauptfenster** (2026-07-10): CLI erkennt Subagent-
  Transkripte (`is_worker`/`parent_session_id`, Liveness siehe oben), app.js
  blendet sie per „Worker"-Schalter ein (⚙-Badge, kein ↻-Rollover, Zähler
  „X aktiv (+Y Worker)"). Der alte `show-workers`-Toggle „Leere" (Sessions ohne
  Kontextfenster) heißt im Code jetzt `show-empty`/`isEmpty`/`session--empty`.
- **Karten-Sortierung wählbar** (2026-07-10): Dropdown in der Topbar —
  Auslastung (Default, wie „gelernte Klippe" 4) / Ort (Pfad) / Startzeit
  (älteste zuerst; CLI liefert dafür `started_at` = Timestamp des ersten
  Events). Persistiert als `display.sort` via /settings. Gruppen-Reihenfolge
  echte Sessions → Worker → leere bleibt immer erhalten. Topbar bricht in
  schmalen Fenstern um (`flex-wrap`), Launcher-Fenster jetzt 680×640.
- **⚡/📁 landen auf der richtigen Arbeitsfläche**: Claude Code ersetzt den
  Terminal-Titel durch den aktuellen `aiTitle` — Fenster-Match daher über
  cwd **und** letzten ai-title (Helfer `_wmctrl_windows`,
  `_find_session_window`, `_find_file_manager_window`). 📁 fokussiert ein
  vorhandenes Dateimanager-Fenster statt neu zu öffnen; sonst erst
  `wmctrl -s <desktop>` des Session-Terminals, dann `xdg-open`.
  Match-Regeln (2026-07-10 verschärft, nachdem ⚡ auf falschen Arbeitsflächen
  landete): nur Terminal-/IDE-Klassen kommen infrage (ein Browser-Tab mit dem
  Verzeichnisnamen im Titel gewinnt sonst und zieht auf SEINE Arbeitsfläche);
  seit 2026-07-27 zählt auch `obsidian` als IDE-Klasse — Obsidian-Plugins
  starten claude headless (SDK-Modus ohne Terminal/`WINDOWID`), das
  Vault-Fenster ist dann das Fenster der Session;
  Stärke ai-title > voller cwd (absolut **und** `~`-abgekürzt — idle-Terminals
  zeigen `~/pfad`) > Basename. Sessions ohne ai-title titeln ihr Terminal nur
  „✳ Claude Code" — dieser generische Titel wird als Fallback genutzt, wenn
  die Session lebt und genau EIN solches Fenster existiert. ai-title-Suche:
  großes Tail-Fenster (256k, ein Tool-lastiger Turn sprengt 64k) mit
  Head-Fallback (`_chat_title_for_sid`).
  **Lebende Sessions matchen exakt über `WINDOWID`** (2026-07-10): Terminals
  (xterm/VTE, auch xfce4-terminal) exportieren `WINDOWID` an ihre Shell; der
  claude-Prozess erbt sie → `/proc/<pid>/environ` nennt das exakte Fenster
  (`_claude_terminal_window_ids`, dezimal; wmctrl-IDs sind hex). Titel sind
  dann egal — wichtig, weil zwei Sessions denselben ai-title tragen können
  (z. B. beide aus einem Handover-Review gestartet) und Fenster-PIDs nicht
  helfen (xfce4-terminal = Single-Daemon, alle Fenster eine PID). Die
  Titel-Heuristik inkl. Arbeitsflächen-Affinitäts-Tiebreaker bleibt als
  Fallback für beendete Sessions und Terminals ohne `WINDOWID`
  (z. B. IDE-integrierte).
  **Pro Session statt pro Verzeichnis** (2026-09-17): früher wurden die
  `WINDOWID`s pro cwd gesammelt — zwei Sessions im selben Verzeichnis (und
  auf derselben Arbeitsfläche) landeten bei ⚡/📁 immer im selben Fenster, und
  ↻/`/exit` hätten ins Terminal der falschen Session getippt. Jetzt:
  sid → PID (Session-Register, siehe oben) → `WINDOWID`
  (`_ClaudeProcs.window_ids`). Die Titel-Heuristik überspringt Fenster, die
  nachweislich ANDEREN registrierten Sessions gehören
  (`foreign_window_ids`); `_exact_session_window` (Injektion) gibt bei
  mehrdeutigem Ergebnis None zurück statt zu raten.
- **Arbeitsfläche + `~`-Pfad auf den Karten** (2026-07-27): server.py löst im
  3-s-Sweeper die Arbeitsfläche des Session-Fensters auf (gleicher Matcher wie
  ⚡ — `WINDOWID` exakt, sonst Titel-Heuristik; Namen aus `wmctrl -d`,
  Chat-Titel-Cache 60 s) und schickt `workspace` + `session_cwd_short`
  (`~`-abgekürzt) im Snapshot; `/scope` liefert analog `scope_short`. app.js
  rendert „Name · ~/pfad" (Präfix gedimmt, `.workspace`), Tooltip nennt
  Arbeitsfläche + vollen Pfad. Ohne wmctrl/zuordenbares Fenster kein Präfix;
  bei wmctrl-Ausfall bleibt der letzte bekannte Wert stehen.
- **Komprimierungsgrenze + Mitteilung** (2026-12-26): Kontextfenster und
  Auto-Compact-Fenster sind zwei Zahlen. Seit Claude Code 2.1.354 (Opus 5.6)
  gilt ohne gespeicherten Wert „auto“ = 400k bei 1M-Modellen (komprimiert bei
  ~367k, mit 1M bei ~967k; `AUTO_COMPACT_RESERVE`), und ein mit `/autocompact`
  gespeicherter Wert (`modelSettings.<modell>.autoCompactWindow`) wird von einer
  neuen Modellversion nicht übernommen. server.py leitet die Grenze aus den
  settings-Dateien ab (`_compact_point`: managed > local > project > user,
  Umgebungsvariable aus `env` zuerst, `autoCompactEnabled: false` = aus) und
  schickt `compact_at`/`compact_source`/`compact_before_rollover` im Snapshot →
  Strich im Balken. `_check_limits` meldet Änderungen je Modell einmal per
  `notify-send` (Stand in `limits.json` neben der `config.json`, nur
  Nutzer-Einstellungen, keine Projekt-Ausnahmen); `_check_observed_compaction`
  meldet als Sicherheitsnetz jede Komprimierung unter 90 % des erwarteten
  Punkts. Idle-Compaction (≥ 200k Token, real nach 55 min Pause, Schlüssel
  `idleCompaction`) ist davon ausgenommen. Einstellungen `limits.{notify,
  rollover_percent}` (Default an/0). `used_percentage` der Statuszeile rechnet
  seit 2.1.336 gegen das Auto-Compact-Fenster, `claude-tokens` gegen das volle.
  Tests nur mit ersetztem `notify-send`.
- **Sticky-Fenster**: Haupt- und Unterfenster pinnen sich beim Laden via
  `POST /sticky` (wmctrl `add,sticky`) auf alle Arbeitsflächen; abschaltbar
  über `windows.sticky` in der Config. Endpoint akzeptiert nur Titel mit
  Präfix „Claude Token Monitor".

**Git:** Repo initialisiert am 2026-07-09 (`main`); die Feature-Runde vom
2026-07-10 liegt als thematische Commits vor (🗑 Chat-Löschen, Worker,
Fenster-Matcher, Karten-Sortierung, Doku). **Phase 5 erledigt (2026-07-10):**
öffentliches Repo <https://github.com/Robbty/claude-token-monitor> ist Remote
`origin`, Release **v0.1.0** getaggt, musl-Tarball
(per `./scripts/build.sh --tarball` reproduzierbar) als Asset hochgeladen.
Siehe `HANDOFF.md` für den Ursprungsauftrag, `HANDOVER.md` für die
Session-Übergabe vom 2026-07-10.
