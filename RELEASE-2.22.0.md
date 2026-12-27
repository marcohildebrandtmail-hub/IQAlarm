# IQAlarm 2.22.0

## Behobene Fehler

- **Uhrzeitkorrektur:** Wird die Systemuhr zurückgestellt, laufen Verzögerungen, Alarmzeiten und Sirenendauer normal weiter. Bisher konnten sie um die Dauer der Korrektur hängen bleiben.
- **Anwesenheitssimulation:** Der HA-Schalter ändert nicht mehr die Konfiguration. Bereits gesammelte Alarmhinweise bleiben beim Umschalten erhalten, und die Schalterstellung übersteht einen Neustart.
- **Falsche PIN:** Fünf Fehlversuche sperren nur noch den Benutzer, der sie eingegeben hat. Eine leere Eingabe zählt nicht als Versuch.
- **Lange Aufnahmen:** Kameraaufnahmen über 30 Sekunden werden nicht mehr vorzeitig abgebrochen. Gespeicherte Videos lassen sich jetzt auch mit Leserechten für die Kamera abrufen.
- **Neustart:** Der Alarmzustand wird gespeichert, bevor Geräte ausgeschaltet werden. Ein hängendes Gerät verzögert das Herunterfahren höchstens um etwa 5 Sekunden.
- **Ungültige Daten:** Lassen sich die gespeicherten Daten nicht laden, erscheint ein Hinweis unter „Reparaturen“ statt endloser Neuversuche.
- **Sensorerkennung:** Namen wie „Motor“, „Monitor“ oder „Block“ werden nicht mehr als Tor oder Schloss vorgeschlagen.

## Neu

- **Sicherung:** Unter **Profile & System → Sicherung** lässt sich die gesamte Konfiguration samt Grundrissen als ZIP-Datei herunterladen und wieder einspielen, auch nach einer Neuinstallation. PIN, Ereignisse und Kameradateien sind nicht enthalten.
- **PIN ändern:** Unter **Einstellungen → Geräte & Dienste → IQAlarm → ⋮ → Neu konfigurieren** lässt sich die PIN ändern oder entfernen, ohne IQAlarm neu einzurichten.
- **Verständliche Meldungen:** Abgelehnte Bedienungen, zum Beispiel Scharfschalten bei offener Tür, zeigen in Home Assistant den Grund ohne technischen Fehlereintrag.
- **Weniger Schreibzugriffe:** Zustand und Konfiguration liegen in getrennten Dateien. Bei reiner Live-Beobachtung wird höchstens alle 30 Sekunden gespeichert, bei scharfer Anlage weiterhin sofort.

## Hinweise zum Update

- Die gespeicherten Daten werden beim ersten Start automatisch aufgeteilt. Bestehende Entitäten und Konfigurationen bleiben unverändert.
- **Rückkehr zu 2.21 oder älter:** Die Konfiguration bleibt erhalten, die Anlage startet dann aber unscharf und ohne Ereignisverlauf.
- **Löschen der Integration** entfernt jetzt auch alle gespeicherten Daten, Grundrisse und Kameradateien. Vorher eine Sicherung herunterladen.
- Der externe Überwachungsdienst schließt jetzt seine Datenbankverbindungen zuverlässig. Dafür `external_monitor/server.py` und `external_monitor/sms_worker.py` auf dessen Server aktualisieren und den Dienst neu starten.
