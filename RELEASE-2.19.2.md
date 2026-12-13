# IQAlarm 2.19.2

## Änderungen

- **CI- & Browser-Tests aktualisiert:** Playwright-Tests auf das aktuelle Live-Bewegungsverhalten im unscharfen Zustand angepasst (30 s vollflächig Lila `#a855f7` + 15 s Ausblenden, vorzeitiges Ausblenden des „Bewegung“-Textes 15 s vor Ende).
- **SVG-Struktur bereinigt:** Das Alpha-Fade-Overlay-Polygon im Grundriss nutzt `class="room-inner"` statt einer doppelten `.room-glow`-Klasse (ohne optische Änderung).
- **Python-Formatierung:** `custom_components/iqalarm/models.py` und `tests/test_room_zones.py` gemäß `ruff format` formatiert.
