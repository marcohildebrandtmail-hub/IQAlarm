# IQAlarm 2.23.0

## Neu

- **IQLight-Anzeige im Live-Grundriss (ohne Zusatzkonfiguration):** Ist `IQLight` installiert, zeigt das Raum-Schild auf dem Live-Grundriss (sowohl in der Lovelace-Karte `custom:iqalarm-floorplan-card` als auch im Tab **Live-Status**) automatisch den aktuellen Lichtzustand je Raum:
  - laufender Ausschalt-Countdown (`Licht 02:45`),
  - aktive Bewegungsmelder-Automatik (`Licht · Automatik`),
  - per Wandschalter eingeschaltetes Dauerlicht (`Licht · Schalter`),
  - Kontakt-, Modus-, Szenen- oder externes Licht (`Licht · Kontakt`, `Licht · Modus`, `Licht · Szene`, `Licht an`),
  - sowie eine dezente Kennzeichnung bei aktivem `Grundlicht`.
- **Automatische Raum- und Gruppen-Zuordnung:** Räume und getrennte Lichtgruppen (z. B. Bad und Dusche) werden ohne doppelte Konfiguration automatisch über Raumnamen, eindeutige Home-Assistant-Bereiche und gemeinsame Sensoren verknüpft. Ohne `IQLight` arbeitet `IQAlarm` unverändert eigenständig weiter.
