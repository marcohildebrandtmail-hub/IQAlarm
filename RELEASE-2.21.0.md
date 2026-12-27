# IQAlarm 2.21.0

## Behobene Fehler

- **Sirene nach dem Entschärfen:** Schlägt das Ausschalten einer Sirene, eines Lichts oder Schalters fehl, versucht IQAlarm es nach 2, 5 und 10 und danach alle 30 Sekunden erneut. Bisher wartete der nächste Versuch bis zum Ende der eingestellten Laufzeit.
- **Fehler fremder Geräte:** Ein unerwarteter Fehler einer anderen Integration bricht Entschärfen, Beenden und die übrigen Aktionen nicht mehr ab.
- **Speicherfehler erkennen:** IQAlarm prüft nach jedem Speichern, ob die Daten wirklich auf dem Datenträger liegen. Bei voller oder schreibgeschützter Karte wird die Änderung abgelehnt, unter „Reparaturen“ erscheint ein Hinweis, und das Speichern wird wiederholt.
- **Externe Überwachung:** Kennt der Dienst die Anlage nicht mehr, meldet sie sich selbst neu an und überträgt einen laufenden Alarm erneut. Die Verbindung steht in den LVL-4-Einstellungen und im neuen Sensor „Externe Überwachung“. Nach drei Minuten ohne Verbindung erscheint ein Hinweis unter „Reparaturen“.

## Externer Überwachungsdienst

- Eine Verbindung, die keine Daten sendet, blockiert den Dienst nicht mehr. Dafür muss `external_monitor/server.py` auf dem Server des Dienstes aktualisiert und der Dienst neu gestartet werden. Das HACS-Update allein genügt nicht.
