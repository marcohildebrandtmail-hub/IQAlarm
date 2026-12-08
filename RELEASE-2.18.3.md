# IQAlarm 2.18.3

- **Rückweg durch noch aktiven Durchgangsraum:** Wenn man z. B. *Büro → Flur EG → Wohnzimmer → Flur EG → Büro* läuft, während der Bewegungsmelder im Flur EG (Shelly 30 s) hardwareseitig noch auf `on` steht und daher keinen neuen Trigger melden kann, erkennt die Live-Visu den 2-Schritt-Übergang über den aktiven Durchgangsraum. Das Wohnzimmer fadet sauber über 10 Sekunden aus statt fälschlich als zweite Person stehen zu bleiben. War der Flur dazwischen aus, bleiben zwei getrennte Personen weiterhin unabhängig sichtbar.
