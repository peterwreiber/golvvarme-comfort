# Vanor från närvarogivare (0.8.0) – kort design

**Varför:** Användaren vill se om komforttiderna stämmer med när toaletterna faktiskt används, och utvärdera om ca en vecka. Analys 2026-12-06: bara 20 % (uppe) / 33 % (nere) av besöken träffar varmt golv. Styrningen ska INTE ändras.

**Mål:** per zon lära vanor ur en närvaro-/rörelsegivare och visa föreslagna komforttider jämfört med nuvarande.
**Icke-mål:** använda förslaget i styrningen (ev. senare), egen datainsamling, reaktiv uppvärmning vid rörelse (golvet är för trögt, ~1 °C/h).
**Anti-mål:** något som ändrar planen/termostaten; krav på givare (tom = funktionen av, tillägget är publikt).

**Tillvägagångssätt:** samma mönster som `refresh_rates` (inlärd uppvärmningstakt): läs HA-historik för givaren var 6:e timme (21 dagar), räkna i `planner.py` (ren funktion, testbar), visa i UI. Alternativ som avfärdades: egen loggning i add-on (ger inget resultat förrän efter veckor, HA har redan 20 d), HA-automation/template (kan inte visa jämförelse i add-on-UI).

**Detaljer:**
- Zoninställning `occupancy_entity` (str, tom standard) i ZONE_KEYS, validering som climate_entity.
- `learn_habits(rows, tz, now, days=21)`: besök = on-perioder, glapp <5 min slås ihop; bara hela lokala dygn; per kategori vardag (mån–fre) / helg (lör–sön) andel dygn med besök per kvart (96), antal besök/dygn; första besök efter 04 (median); `suggest_periods`: kvartar ≥50 % → perioder, luckor <1 h fylls, start 15 min före, kortare än 30 min tas bort; `coverage`: andel besök inom nuvarande comfort_periods.
- Runtime: `habits`, `habits_at`; uppdateras var 6:e timme (fel → försök igen om 30 min), utanför låset.
- API: `status.habits` per zon {days, visits_per_day, weekday/weekend {share[96], periods, first_visit}, coverage, updated}.
- UI: kort "Vanor" per zon: timkarta (24 celler × vardag/helg, intensitet = andel), föreslagna tider vs nuvarande, "x % av besöken på varmt golv".
- Version 0.8.0, inga ändringar i planen.
