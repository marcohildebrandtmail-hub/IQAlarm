# IQAlarm 2.18.0

Einheitliche, ruhige Live-Bewegungsvisualisierung im Grundriss (Panel & Dashboard-Karte, rein optisch ohne Eingriff in die Alarmlogik):

- **30 s fett rot + 20 s weiches Ausfaden:** Unterschiedliche Sensor-Haltezeiten (z. B. Hue ~10 s vs. Shelly 30 s) werden automatisch ausgeglichen, sodass alle Bewegungsmelder gleichmäßig 30 Sekunden ab letzter Bewegung fett rot bleiben und danach über 20 Sekunden weich ausfaden. Solange ein Sensor aktiv bleibt, verschwindet die Person nicht.
- **Raumübergang & Multi-Personen-Tracking:** Löst ein über „Türen / Raumverbindungen“ direkt verbundener Nachbarraum oder eine andere Zone im selben Raum frisch aus, fadet der vorherige Bereich sofort über 10 Sekunden weich aus. Nicht verbundene Räume laufen unabhängig weiter, sodass mehrere Personen parallel verfolgt werden können.
