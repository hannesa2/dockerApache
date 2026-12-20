# Privater Dokumentenindex und MCP-Server

Dieses Dokument beschreibt die lokale, vertrauliche Dokumentensuche für
OwnCloud-Dateien auf dem Beelink. Es ist die zentrale deutschsprachige
Dokumentation für OCR, Indexierung und den späteren MCP-Server und muss bei
Änderungen an der Implementierung aktuell gehalten werden.

## Zielarchitektur

```text
Beelink
  /daten/beelink-runtime/rootfs/daten/owncloud/data/hannes/files/privateDok
      └─ OwnCloud-Originaldaten (nur lesen)

  /daten/beelink-runtime/rootfs/daten/document-index/hannes
      ├─ extrahierter Text
      └─ SQLite-FTS5-Index

  MCP-Server
      └─ fragt ausschließlich den separaten Dokumentenindex ab

Mac
  ├─ GitHub Copilot CLI
  └─ Ollama (lokales LLM)
```

Die Originaldateien bleiben auf dem Beelink. Der Mac erhält später nur die für
eine Antwort benötigten Suchtreffer bzw. Textausschnitte über das private
Netzwerk.

## Sicherheitsregeln

- Unterhalb des OwnCloud-Quellpfads dürfen keine Dateien erzeugt, geändert,
  umbenannt oder gelöscht werden.
- Der Index liegt außerhalb des OwnCloud-Datenverzeichnisses:
  `/daten/beelink-runtime/rootfs/daten/document-index/hannes`
- OCR-Zwischendateien werden im Indexziel erzeugt und nach der Verarbeitung
  gelöscht.
- Keine Online-OCR, keine Cloud-Dokumentensuche und keine externen
  Embedding-Dienste verwenden.
- Der MCP-Server darf nicht direkt aus dem Internet erreichbar sein.
  Verwende ausschließlich LAN, VPN oder einen SSH-Tunnel.
- Der Index muss mit restriktiven Dateirechten betrieben werden. Das
  Indexverzeichnis wird vom Script mit `0700` angelegt.
- Der lokale MCP-Server benötigt später eigene Zugriffskontrollen, wenn
  mehrere vertraute Personen darauf zugreifen.

Hinweis: Ein lokaler MCP-Server verhindert nicht automatisch, dass Text an ein
Cloud-LLM gesendet wird. Für vollständig lokale Verarbeitung müssen Copilot CLI
und Ollama mit einem lokalen Modell betrieben werden. Ollama läuft in diesem
Setup auf dem leistungsstarken Mac.

## OCR und Indexierung

Das Script befindet sich unter:

```text
document-index/index-documents.py
```

Es verarbeitet derzeit:

- PDF: vorhandenen Text mit `pdftotext`, ansonsten OCR mit `ocrmypdf`
- DOCX: `pandoc`
- DOC, ODT und RTF: `pandoc` oder LibreOffice
- PNG, JPG und andere Bilder: Tesseract OCR
- TXT, Markdown, CSV, JSON, XML, YAML und ähnliche Textdateien direkt

Benötigte Pakete auf dem Beelink:

```bash
sudo apt install ocrmypdf tesseract-ocr tesseract-ocr-deu \
  tesseract-ocr-eng poppler-utils pandoc
```

Die Indexierung muss direkt auf dem Beelink mit interaktivem `sudo` gestartet
werden:

```bash
cd /home/hannes/git/dockerApache
sudo -v
sudo python3 document-index/index-documents.py
```

Standardpfade:

```text
Quelle:
/daten/beelink-runtime/rootfs/daten/owncloud/data/hannes/files/privateDok

Index:
/daten/beelink-runtime/rootfs/daten/document-index/hannes
```

Weitere Ausführungen verarbeiten nur geänderte Dateien. Nach einem erfolgreich
abgeschlossenen Lauf enthält der Index keine Einträge außerhalb der aktuellen
Quelle mehr. Bei einem Abbruch kann ein älterer Index unverändert bestehen
bleiben. Ein vollständiger
Neuaufbau ist möglich mit:

```bash
sudo python3 document-index/index-documents.py --force
```

Für einen Test mit einem separaten Verzeichnis können Quelle und Ziel
überschrieben werden:

```bash
python3 document-index/index-documents.py \
  --source /pfad/zu/testdaten \
  --output /tmp/document-index-test
```

Der aktuelle Index ist ein lokaler SQLite-FTS5-Volltextindex. Ein späterer
semantischer Index mit Ollama-Embeddings kann ergänzt werden; er darf ebenfalls
nicht in den OwnCloud-Originalpfad schreiben.

## MCP-Server

Das read-only-MCP-Script befindet sich unter:

```text
document-index/mcp-server.py
```

Es bietet derzeit diese Werkzeuge:

- `search_documents(query, limit)` für SQLite-FTS5-Volltextsuche
- `get_document(path, max_chars)` für extrahierten Text eines Treffers
- `index_status()` für Dokumenten- und Fehleranzahl

Das Script:

1. öffnet die SQLite-Datenbank ausschließlich read-only,
2. fragt nur den separaten SQLite-Index ab,
3. gibt Suchtreffer und begrenzte Textausschnitte zurück,
4. verändert niemals OwnCloud-Dateien,
5. liest keine Originaldateien,
6. überträgt keine vollständigen Dokumente automatisch.

Der Server läuft auf dem Beelink, damit der Index zentral bleibt. Vorbereitung
auf dem Beelink:

```bash
cd /home/hannes/git/dockerApache
sudo -v
sudo document-index/install-mcp-server.sh
```

Die Installation legt die virtuelle Python-Umgebung unterhalb des separaten
Indexverzeichnisses an, nicht in OwnCloud.

Der Installer setzt den separaten Index und die virtuelle Umgebung auf den
aufrufenden Benutzer (`SUDO_USER`). Dadurch kann Copilot CLI den MCP-Server
über SSH ohne interaktives Root-Passwort starten. Der OwnCloud-Quellpfad wird
davon nicht berührt.

Da `/daten/beelink-runtime` aus Sicherheitsgründen `0700 root:root` sein kann,
setzt der Installer zusätzlich gezielte ACLs: Der aufrufende Benutzer erhält
nur Traversierungsrechte auf den übergeordneten Runtime-Verzeichnissen und
Lese-/Ausführungsrechte auf `document-index`. Der OwnCloud-Quellpfad erhält
keine ACL.

Falls Debian das Environment ohne `pip` angelegt hat, einmalig installieren:

```bash
sudo apt install acl python3-pip python3-venv
sudo rm -rf -- /daten/beelink-runtime/rootfs/daten/document-index/mcp-venv
sudo document-index/install-mcp-server.sh
```

Das Venv wird mit einem kopierten Python-Interpreter angelegt. Das ist
notwendig, weil der System-Interpreter auf dem Beelink nicht für den normalen
SSH-Benutzer ausführbar sein muss.

Der Server verwendet derzeit die MCP-1.x-Python-API. Deshalb installiert der
Installer bewusst `mcp<2`; MCP 2.x hat die `FastMCP`-API umbenannt.

Der Server kann lokal auf dem Beelink getestet werden:

```bash
/daten/beelink-runtime/rootfs/daten/document-index/mcp-venv/bin/python \
  document-index/mcp-server.py
```

Der Server verwendet standardmäßig stdio. Für Copilot CLI auf dem Mac wird er
am sichersten über SSH als stdio-Prozess gestartet; dadurch muss kein MCP-Port
im LAN oder Internet geöffnet werden.

Zuerst auf dem Mac testen:

```bash
ssh beelink \
  /daten/beelink-runtime/rootfs/daten/document-index/mcp-venv/bin/python \
  /home/hannes/git/dockerApache/document-index/mcp-server.py \
  --database /daten/beelink-runtime/rootfs/daten/document-index/hannes/documents.sqlite3
```

Der Prozess wartet dann auf MCP-Eingaben. Das ist normal; mit `Ctrl-C` beenden.
Es darf in diesem SSH-Befehl kein interaktives `sudo` verwendet werden.

Danach auf dem Mac für Copilot CLI registrieren:

```bash
copilot mcp add private-documents -- \
  ssh beelink \
  /daten/beelink-runtime/rootfs/daten/document-index/mcp-venv/bin/python \
  /home/hannes/git/dockerApache/document-index/mcp-server.py \
  --database /daten/beelink-runtime/rootfs/daten/document-index/hannes/documents.sqlite3
```

Verbindung prüfen:

```bash
copilot mcp list
copilot mcp get private-documents
```

Der Server sollte auf dem Beelink laufen, damit der Index zentral bleibt. Copilot
CLI auf dem Mac verbindet sich über das private WLAN, VPN oder einen
abgesicherten SSH-Tunnel. Ollama bleibt auf dem Mac und wird von Copilot CLI als
lokales Modell verwendet.

In Copilot CLI das lokale Ollama-Modell auswählen:

```text
/model
```

Danach ein Modell unter `Local and self-hosted` auswählen. Für einen ersten
Suchtest:

```text
Suche im privaten Dokumentenindex nach "Suchbegriff" und nenne mir die
passenden Dateipfade mit kurzen Auszügen.
```

`COPILOT_OFFLINE=true` darf für diese SSH-MCP-Konfiguration nicht gesetzt
werden, weil Copilot CLI sonst den MCP-Server auf dem Beelink nicht erreichen
kann. Ollama bleibt trotzdem lokal auf dem Mac.

## Änderungsregeln

Bei Änderungen an einem der folgenden Punkte muss dieses Dokument im selben
Change aktualisiert werden:

- Quell- oder Zielpfade
- unterstützte Dateiformate oder OCR-Befehle
- Indexschema oder Suchverhalten
- MCP-Tools, Transport oder Authentifizierung
- Netzwerkzugriff und Datenschutz
- Start, Wartung oder Backup des MCP-Servers
