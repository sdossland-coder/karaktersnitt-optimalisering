# Optimalisering av karaktersnitt

Et Python-verktøy som hjelper en NHH-student velge **valgfag** og **semesterplassering**
slik at forventet karaktersnitt maksimeres, gitt obligatoriske fag og hvor mange fag
graden skal inneholde. Datakilden er DBH (Database for statistikk om høyere utdanning),
tabell **308 «Karakterer (aggregert)»**.

> ⚠️ **Forbehold:** Historiske karakterer predikerer ikke fremtidige resultater.
> Verktøyet optimaliserer **kun** for snitt, og tar ikke hensyn til faglig interesse,
> forkunnskapskrav, timeplankollisjoner eller karriererelevans. Bruk resultatet som
> ett innspill — ikke en fasit. Se hele forbeholdslisten nederst.

---

## Modell (låst)

- **Enkelt snitt:** alle fag teller likt, ingen studiepoengvekting.
- **Forventet karakterpoeng:** A=5, B=4, C=3, D=2, E=1. Beregnet **kun** over karakterene
  A–E (F/G/H/T/X teller ikke):
  `forventet_poeng = Σ(poeng·antall) / Σ(antall)` over A–E.
- **Mål:** maksimer summen/snittet av forventet poeng over fagene som inngår i graden
  (obligatoriske + valgte valgfag).

Samme emne kan ha ulik karakterfordeling vår vs. høst. Verktøyet regner derfor forventet
poeng **per emne** og **per emne × semestertype**, og plasserer fleksible fag (data begge
semestre) i det semesteret som gir høyest poeng — med mindre kapasitet tvinger noe annet.

## Optimalisering

Tilordningsproblem løst som ILP med `pulp`/CBC: binær `x[emne, termin]`. Velger hvilke
valgfag som tas **og** hvilket semester hvert fag (også obligatoriske) legges i, under
manuell kapasitet per termin. Faller tilbake til en grådig heuristikk hvis `pulp` mangler.

---

## Installasjon

```bash
python -m pip install -r requirements.txt
```

Krever Python 3.10+. Avhengigheter: `requests pandas pulp rich streamlit pytest pyarrow openpyxl`.

## Viktig: institusjonskode

**NHH har DBH-kode `1240`** (ikke 1235). Default i verktøyet er derfor `1240`.
Rådata caches som parquet i `./cache/` slik at gjentatte kjøringer ikke spør API-et på nytt.

---

## Bruk — CLI

```bash
python cli.py \
    --institusjon 1240 \
    --obligatoriske FIE400E FIE402 FIE441 \
    --n 8 \
    --prefiks FIE BUS \
    --semestre 2026H 2027V 2027H \
    --kapasitet 2026H=5 2027V=3 2027H=4 \
    --aar 3 \
    --ok-n \
    --eksport plan.xlsx
```

- `--obligatoriske` tas uansett (basiskoder, uten `-N`-versjonssuffiks).
- `--prefiks` foreslår en pool fra alle emner med de bokstavprefiksene; eller bruk
  `--pool` for en eksplisitt liste.
- `--kapasitet TERMIN=ANTALL` settes individuelt per termin (default 4).
- `--aar` = antall historiske år (default 3); `--gjeldende-aar` styrer hvilke år som hentes
  (siste komplette år = gjeldende − 1).
- `--ok-n` viser i tillegg kapasitets-marginalanalysen der N økes med 1 (du tar ett fag til).
- `--greedy` bruker heuristikken i stedet for ILP.
- `--ers CODE...` + `--ers-min N` (default 1): ERS-kravet — du må ta minst N fag fra
  denne gruppen. Generelle krav-grupper: `--krav NAVN=MIN=CODE1,CODE2,...` (kan gjentas).
- `--avdeling KODE...`: avgrens valgfag-poolen til ett eller flere institutt/fakultet
  (DBH `Avdelingskode`). `--list-avdelinger` skriver ut institusjonens avdelinger og avslutter.
- `--ekskluder KODE...`: utelat bestemte fag fra vurderingen — optimaliseringen velger
  automatisk nest beste fag i stedet (respekterer også ERS-krav).
- `--emnenavn-fil sti.csv`: CSV med emnenavn (leser ellers `./emnenavn.csv` automatisk).

### Emnenavn

DBH tabell 308 inneholder **ikke** emnenavn (feltet er alltid tomt — karakterweb.no henter
navn fra NHH sin emnekatalog, en separat kilde). Verktøyet viser derfor navn fra en valgfri
lokal fil `emnenavn.csv` i prosjektmappen:

```
emnekode;navn
FIE402;Corporate Finance
BUS446;Sustainable Business Models
```

Koder normaliseres til basiskode (uten `-N`-suffiks). Repoet inneholder en liten startfil
med ERS-fagene og noen eksempler; utvid den selv med de emnene du bruker.

### Ekskludere fag

Vil du ikke ha et bestemt fag i planen (allerede tatt, ikke interessant), ekskluder det —
verktøyet finner automatisk nest beste fag som får plass, og oppdaterer snitt og
sensitivitetstabellene:

```bash
python cli.py ... --ekskluder FIE459 FIE446
```

I Streamlit gjøres dette i en flervalgsmeny over resultatet; planen re-optimaliseres
umiddelbart uten å trykke «Optimaliser» på nytt.

### Velg fakultet / institutt

DBH tabell 308 har en `Avdelingskode`-dimensjon (institutt/fakultet) — samme inndeling som
karakterweb.no bruker. List avdelingene og filtrer poolen til en av dem:

```bash
python cli.py --institusjon 1240 --list-avdelinger
# -> 145000 Institutt for finans, 160000 Institutt for foretaksøkonomi, ...

python cli.py --institusjon 1240 --obligatoriske FIE400E FIE402 FIE441 --n 7 \
    --avdeling 145000 \
    --semestre 2026H 2027V 2027H --kapasitet 2026H=5 2027V=3 2027H=4
```

Hvert emne knyttes til avdelingen med flest kandidater (dominerende eier). `--avdeling` kan
kombineres med `--prefiks` (snitt av begge filtre) eller med `--pool` (avgrenser den oppgitte
poolen). I Streamlit velges fakultet i en flervalgsmeny i sidefeltet.

### ERS-krav (minst ett fag fra en gruppe)

NHH krever at minst ett fag i graden er et **ERS-fag** (Ethics, Responsibility and
Sustainability). Legg til kravet slik:

```bash
python cli.py --institusjon 1240 \
    --obligatoriske FIE400E FIE402 FIE441 --n 8 --prefiks FIE BUS \
    --ers ACC413 BUS446 BUS465 ECN421 ENE423 ETI450 ETI452 FIE459 --ers-min 1 \
    --semestre 2026H 2027V 2027H --kapasitet 2026H=5 2027V=3 2027H=4
```

Optimaliseringen velger da automatisk det beste ERS-faget som får plass (markeres med
«ERS» i kolonnen *Krav*), og fagbytte-analysen vil aldri foreslå å bytte det ut hvis det
er eneste fag som dekker kravet. Et obligatorisk fag som tilfeldigvis er ERS-medlem dekker
også kravet. Krav-gruppene respekteres i alle sensitivitetsanalysene.

> Merk: semestertilgjengelighet utledes fra historiske karakterdata (§4B), ikke fra den
> offisielle fremtidige emnekatalogen. Et ERS-fag som katalogen viser uten semester (f.eks.
> BUS465/ETI450) kan likevel være plasserbart hvis det har karakterer i de valgte årene —
> sjekk mot studieplanen før du låser planen.

### Eksempel-output (NHH, ekte data 2023–2025)

```
                               Semesterplan
┌────────┬──────┬────────┬─────────────────┬────────────────┬─────────────┐
│ Termin │ Type │ Antall │ Obligatoriske   │ Valgfag        │ Forv. snitt │
├────────┼──────┼────────┼─────────────────┼────────────────┼─────────────┤
│ 2026H  │ høst │ 1      │                 │ FIE461         │ 4.471       │
│ 2027H  │ høst │ 4      │ FIE400E, FIE402 │ FIE437, FIE442 │ 3.994       │
│ 2027V  │ vår  │ 3      │ FIE441          │ FIE445, FIE446 │ 4.816       │
└────────┴──────┴────────┴─────────────────┴────────────────┴─────────────┘
Forventet totalsnitt: 4.362 poeng  (≈ karakter B)
```

**Marginalanalyse — kapasitet (N fast):** «+1 plass i 2026H → snitt +0.0X», sortert slik
at det mest lønnsomme semesteret vises øverst. Med N fast flytter +1 plass bare fag mellom
terminer (kan løfte snittet ved å flytte et fleksibelt fag til sitt bedre semester) og er
aldri negativ:

```
 Sensitivitet — kapasitet (+1 plass, N fast)
┌────────┬───────────┬─────────────┬─────────┐
│ Termin │ Snitt før │ Snitt etter │ Endring │
├────────┼───────────┼─────────────┼─────────┤
│ 2027V  │ 4.362     │ 4.402       │ 0.0397  │   ← mest å hente her
│ 2026H  │ 4.362     │ 4.362       │ 0.0000  │
│ 2027H  │ 4.362     │ 4.362       │ 0.0000  │
└────────┴───────────┴─────────────┴─────────┘
```

Med `--ok-n` vises også varianten der N økes med 1 (snittet kan da gå ned hvis det ekstra
faget drar ned).

---

## Bruk — Streamlit

```bash
streamlit run app.py
```

Fyll inn obligatoriske fag, N, semestre, kapasitet per termin og pool/prefiks i sidefeltet,
trykk **Optimaliser** og se planen, sensitivitetstabeller og last ned CSV.

---

## Test

```bash
python -m pytest tests/ -q
```

Tester dekker forventet-poeng-beregningen, per-semester poeng (ulik vår/høst-fordeling),
semestertilgjengelighet, at ILP respekterer kapasitet per termin og velger riktig antall
valgfag, at et fleksibelt fag havner i sitt beste semester (og presses til dårligere når
kapasitet tvinger det), og at kapasitets-marginalanalysen gir ikke-negativ snittendring
med N fast.

---

## Arkitektur

| Fil | Ansvar |
|-----|--------|
| `core.py` | All logikk: DBH-klient + cache, aggregering (§4A/§4B), ILP + grådig fallback (§5), sensitivitet (§6), eksport. Rene funksjoner med type-hints. |
| `cli.py`  | `argparse`-grensesnitt, `rich`-tabeller. |
| `app.py`  | `streamlit`-frontend. |
| `tests/`  | `pytest`-tester. |

### DBH-API (tabell 308) — slik verktøyet spør

- Data: `POST https://dbh.hkdir.no/api/Tabeller/hentJSONTabellData`
- Metadata: `POST https://dbh.hkdir.no/api/Tabeller/Tabell` med `{"tabell_id":308}`
- Bruk **`groupBy`** med dimensjoner (`Institusjonskode, Emnekode, Årstall, Semester,
  Karakter`); summeringskolonnene (`Antall kandidater totalt/kvinner/menn`) kommer
  automatisk. Wildcard `variabler:["*"]` og det å liste summeringsvariabler gir HTTP 400.
- `Semester`: **1 = vår, 3 = høst**. HTTP **204** = gyldig spørring uten treff.
- Emnekoder har versjonssuffiks (`ACC420N-1`); verktøyet aggregerer over `-N`-varianter
  til basiskoden.

---

## Forbehold (det programmet kommuniserer)

- Historiske karakterer predikerer ikke fremtidige; vanskelighetsgrad, sensor og pensum endres.
- Lavt datagrunnlag (`n_AE < 20`) gjør forventet poeng ustabilt — flagges som `(!)`.
- Emnekoder gjenbrukes/endres over tid; verktøyet verifiserer at koder i poolen finnes i data.
- DBH rapporterer ikke karakterer fra utvekslingsemner i utlandet.
- Verktøyet optimaliserer for snitt alene — ikke faglig interesse, forkunnskapskrav,
  timeplankollisjoner (utover semester) eller karriererelevans.
- Standardfeilen for forventet poeng vises som informasjon, men brukes **ikke** i selve
  optimaliseringen (jf. låst modell).
