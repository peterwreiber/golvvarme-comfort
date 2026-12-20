# Golvvärme Comfort – flera zoner (0.7.0)

Datum: 2026-12-04. Status: utkast, väntar på godkännande.

## Varför

Peter har kopplat in en Meross-termostat (MTS215MA, Matter) för elgolvvärmen på **toan på övervåningen**. Golvvärme-appen
styr i dag bara SENZ-termostaten på toan nere (`climate.golvvarme`). Båda golven ska prisstyras av samma app, men de
används vid olika tider och värms olika fort, så varje toa behöver egna komforttider, temperaturer och förvärmning
(Peters val: "B – egen zon per toa", genomförande "1 – zoner i samma app").

## Mål

- En installation styr 1–4 termostater ("zoner"), var och en med egen plan.
- Toa nere fortsätter exakt som i dag efter uppdateringen: samma inställningar, samma beteende, samma HA-sensorer.
- Toa uppe kan läggas till och slås på från appen utan att röra toan nere.
- Fungerar för andra användare av den publika appen (generiskt, inga hårdkodade entiteter).

## Icke-mål

- Ingen gemensam effektbegränsning mellan zonerna (de får värma samtidigt).
- Ingen ändring av hur planen räknas (planner-logiken är densamma, bara körd per zon).
- Inga nya prisgivare eller närvarologik.

## Anti-mål (misslyckat även om det "fungerar")

- Toa nere byter beteende, tappar inställningar eller får nya sensornamn vid uppdateringen.
- Ett fel i en zon (termostat otillgänglig) stoppar eller påverkar den andra zonen.
- Fler skrivningar till SENZ-molnet än i dag.

## Begränsningar

- Meross syns ännu inte i HA; Peter parkopplar den via Matter. Sannolikt `hvac_modes: off, heat`, inget `auto` → appens
  befintliga reservtemperatur-återlämning används (`fallback_temp`). Exakta egenskaper verifieras när den finns.
- Regel [[feedback-nibe-egen-test-first]]: tester + fråga innan deploy och push. Inget pushas utan OK.
- Ingress-UI måste fungera i HA-appen på telefonen (inga `<input type=time>`).

## Angreppssätt (övervägda)

1. **Zoner i samma app** – VALT. Gemensamma husinställningar + en lista zoner; planen körs per zon. Mest arbete men
   rätt modell, och fungerar för alla som använder appen.
2. Installera appen en gång till som kopia – snabbt, men dubbla paneler/prisinställningar och ohållbart för andra.
3. Samma schema med temperatur per toa – enklare, men motsäger valet av egna tider.

## Design

### Inställningar (settings.json)

```json
{
  "price_entity": "...", "expensive_mode": "...", "expensive_percent": 0, "expensive_price": 0, "expensive_min_price": 0,
  "cheap_boost_below": 0, "presence_entity": "...", "presence_grace_minutes": 0, "presence_long_away_hours": 0,
  "presence_near_km": 0, "share_usage": true, "vacation": {"enabled": false, "start": "", "end": "", "temp": 15},
  "zones": [
    {"id": "main", "name": "Toa nere", "enabled": true, "climate_entity": "climate.golvvarme", "conflict_automation": "",
     "comfort_temp": 21, "economy_temp": 17, "setback_temp": 15, "comfort_periods": [...], "heatup_rate": 1,
     "cooldown_rate": 0.45, "learn_rates": true, "max_preheat_hours": 2, "holding_share": 0.3, "comfort_reduction": 2,
     "price_aware_preheat": true, "power_kw": 1, "fallback_temp": 20}
  ]
}
```

- **Gemensamt**: elpris, dyr el-gränser, billig-el-höjning, närvaro (inkl. närhetsradie), semester (inkl. semestertemp),
  anonym statistik.
- **Per zon**: id, namn, på/av, termostat, konfliktautomation, alla temperaturer, komforttider, förvärmning, inlärda
  takter, hålleffekt, komfortsänkning, effekt (kW), reservtemperatur.
- `planner.validate` delas i `validate_shared` och `validate_zone`; en zon valideras genom att slå ihop
  `{**shared, **zone}` och köra dagens kontroller, så planner-funktionerna fortsätter ta en platt config.
  `build_plan(effective({**shared, **zone}, learned_for_zone), ...)` – ingen ändring i själva planeringen.
- **Migrering**: en gammal platt settings.json (ingen `zones`) blir automatiskt en zon `id: "main"`, namn "Golvvärme",
  med alla zon-nycklar från den gamla filen; gemensamma nycklar flyttas upp. Sparas i nya formatet vid första sparning.
  Toa nere döps om till "Toa nere" efter deploy.
- Zon-id: `main` för den första/migrerade; nya zoner får id från namnet (a–z, 0–9, `_`, unikt), som aldrig ändras även om
  namnet ändras. Max 4 zoner, minst 1.

### Styrning (Controller)

- Körtidsläge per zon flyttas till en `ZoneRuntime` (last_write, equivalent, last_request, unconfirmed, stuck_reported,
  committed, plan, status, summary_cache, inlärda takter + tidpunkt). Delat: priser, närvaro, tidszon, händelselogg.
- `tick()` hämtar priser och närvaro en gång, sedan för varje zon i tur och ordning: läs termostat, planera, skriv.
  Fel i en zon fångas och visas som zonens status; nästa zon körs ändå.
- Skrivspärr (5 min), obekräftade skrivningar och inlärning är per zon/termostat.
- Avstängd zon, borttagen zon eller bytt termostat → `hand_back` för just den termostaten. Vid tilläggsstopp lämnas
  alla påslagna zoner tillbaka.
- Händelser får fältet `zone` (id); UI filtrerar per zon. Gamla händelser utan zon visas under `main`.

### HA-sensorer

- Zon `main`: `sensor.golvvarme_comfort_mal` och `sensor.golvvarme_comfort_status` (oförändrade namn).
- Övriga: `sensor.golvvarme_comfort_<id>_mal` / `_status`, friendly_name "Golvvärme Comfort <namn> mål/status".

### API

- `GET /api/status?zone=<id>` – zonens status + plan, plus `zones: [{id, name, enabled, message, target, error}]` för
  flikarna. Utan `zone` → första zonen (bakåtkompatibelt för skript).
- `GET /api/history?zone=<id>`, `GET /api/events?zone=<id>` – motsvarande per zon.
- `GET/POST /api/settings` – hela objektet i nya formatet (POST slår ihop gemensamma nycklar; `zones` ersätts som helhet
  om den skickas). Peters hjälpskript (`claude-koll/bin/golvvarme-api.mjs` m.fl.) uppdateras om de läser platta nycklar.
- `POST /api/disable-conflict` tar `{"zone": "<id>"}`.

### Gränssnitt

- Flikrad överst med zonnamnen (visas bara när det finns fler än en zon). Vald zon sparas i localStorage.
- Status, plan-graf, historik, dagens kostnad och händelser visar vald zon.
- Inställningar: avsnittet för zonen (namn, på/av, termostat, temperaturer, tider, förvärmning) överst, sedan
  "Gemensamt för alla zoner" (elpris, dyr el, närvaro, semester). Knappar "Lägg till zon" och "Ta bort zon" (ta bort
  kräver bekräftelse, lämnar tillbaka termostaten, går inte för sista zonen). Ny zon startar avstängd ("visar bara plan")
  med standardvärden.

### Test

- Enhetstester: migrering platt → zoner (alla värden bevarade), validering per zon och gemensamt, två zoner planeras
  oberoende, fel i en zon stoppar inte den andra, skrivspärr per zon, hand_back vid avstängning/borttagning,
  sensornamn, API med `?zone`. Befintliga 75+ tester ska passera (anpassade till nya formatet där de testar settings).
- Torrkörning mot riktiga HA från Tower (NO_PUBLISH=1, kopia av nuvarande settings.json) innan deploy: toa nere ska
  ge identisk plan som 0.6.2.

### Utrullning

1. Gren `zoner` från main (6276b03), version 0.7.0.
2. Tester + torrkörning → visa Peter → OK → deploy (backup `/share/golvvarme_local_0.6.2_<datum>.tar.gz` +
   settings-kopia i `data/ha-backup/<datum>-golvvarme-zoner/`).
3. Döp zon `main` till "Toa nere", lägg till "Toa uppe" (avstängd) när Meross finns i HA, Peter slår på.
4. Push till GitHub först efter Peters OK.

## Lämnat åt byggaren

- Exakt flik-/formulärlayout inom befintlig stil.
- Intern struktur för ZoneRuntime och hjälpfunktioner.
