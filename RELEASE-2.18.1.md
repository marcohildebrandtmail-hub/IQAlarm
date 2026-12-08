# IQAlarm 2.18.1

Feinschliff der unscharfen Live-Bewegungsvisualisierung im Grundriss (Panel & Dashboard-Karte, scharfe Alarmanlage bleibt unverändert Rot):

- **Akute Bewegung in Lila (`#a855f7`):** Im unscharfen Live-Betrieb leuchten erkannte Bewegungen in Räumen, Raumzonen und im Raumschild kräftig lila, klar getrennt von Rot (scharfer Alarm / Kamera-Person).
- **120 s weiches Alpha-Ausfaden ohne Grau:** Ohne direkten Raum- oder Zonenwechsel fadet der zuletzt gemeldete Bereich nach 30 s über **120 Sekunden** sauber per Deckkraft-Überlagerung über dem Türkis aus. Bei einem direkten Raum- oder Zonenübergang fadet der vorherige Bereich weiterhin über **10 Sekunden** aus.
