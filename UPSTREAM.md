# Upstream-Updates prüfen und übernehmen

Upstream: https://github.com/ajachierno/ha-airversa-diffuser-int (MIT). Dieser Fork startet bei Tag `v2.0.1`
(Commit `fcde901`, im Repo als erster Commit abgelegt; die Upstream-Historie ist nicht importiert).
Domain bleibt `airversa_diffuser`, die Versionsnummer trägt das Suffix `-vcr.N`.

## Prüfen
```bash
git remote add upstream https://github.com/ajachierno/ha-airversa-diffuser-int.git   # einmalig
git fetch upstream --tags
git log --oneline v2.0.1..upstream/main -- custom_components     # neue Upstream-Commits
git diff v2.0.1 upstream/main -- custom_components CHANGELOG.md  # was ändert sich?
```
Auch Releases/Issues auf GitHub ansehen (neues Gerätemodell, BLE-Protokolländerung, HA-Mindestversion).

## Übernehmen
Der Fork hat keine gemeinsame Git-Historie mit Upstream, deshalb die Differenz als Patch einspielen:
```bash
git checkout -b upstream-vX.Y.Z
git diff v2.0.1 upstream/main -- custom_components README.md CHANGELOG.md hacs.json | git apply -3
```
`-3` legt Konflikte als Marker in die Dateien (Schwerpunkte: `diffuser.py`, `const.py`, `manifest.json`).
Konflikte von Hand lösen, dabei unsere Phasen A–J behalten und Upstream-Änderungen einarbeiten.
Danach: `manifest.json` auf `X.Y.Z-vcr.1` setzen, `pyflakes custom_components tests`, beide Tests in `tests/`, Merge nach `main`.
Den Basis-Tag im Fork nachziehen: `git tag upstream-vX.Y.Z upstream/main` (ab dann `v2.0.1` in den Befehlen durch diesen Tag ersetzen).

## Regeln
- Den Handshake-PIN nicht zusätzlich kodieren oder in Kommentare/Doku schreiben. Er steht als Werksstandard so im Upstream-Code und bleibt dort unverändert.
- Vor dem Commit `gitleaks detect` ausführen.
- Deployment erst nach Freigabe: `./deploy.sh`, dann HA-Neustart über den Koordinator.
