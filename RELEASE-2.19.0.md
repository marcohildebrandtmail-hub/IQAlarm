# IQAlarm 2.19.0

Vereinfachte, streng chronologische Live-Bewegungsvisualisierung im unscharfen Grundriss (Panel & Dashboard-Karte, Alarmlogik unverändert):

- **Raumübergangs-Handoff entfernt:** Keine heuristische Verkürzung über Nachbarräume mehr — alle Räume und Raumzonen blenden streng in der Reihenfolge aus, in der sie verlassen wurden, sodass der Laufweg eindeutig erkennbar bleibt.
- **Einheitliches Timing für alle Bewegungsmelder:** Solange ein Sensor `on` ist, bleibt der Bereich dauerhaft fett lila. Nach `off` gleicht IQAlarm die Hardware-Haltezeit automatisch auf **30 s ab letzter Bewegung** an (Shelly ~30 s + 0 s, Hue ~10 s + 20 s) und fadet anschließend für alle Sensoren gleich über **15 s** weich aus (Text „Bewegung“ verschwindet zu Beginn des Ausfadens).
