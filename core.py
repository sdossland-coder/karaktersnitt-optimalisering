"""core.py — kjernen i karaktersnitt-optimalisereren.

All logikk: datahenting fra DBH (tabell 308), aggregering til forventet karakterpoeng
per emne og per emne x semestertype, ILP-optimalisering av fagvalg + semesterplassering,
og sensitivitetsanalyser. Rene funksjoner med type-hints; eneste I/O er DBH-kall og
lokal cache.

Snitt-modellen er LÅST (se oppgavens §1):
  - enkelt snitt, alle fag teller likt
  - forventet poeng A=5, B=4, C=3, D=2, E=1, beregnet KUN over karakterene A-E
  - maksimer summen/snittet av forventet poeng over fag som inngår i graden
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import pandas as pd

# --------------------------------------------------------------------------- #
# Konstanter (LÅST modell)
# --------------------------------------------------------------------------- #
GRADE_POINTS: dict[str, int] = {"A": 5, "B": 4, "C": 3, "D": 2, "E": 1}
"""Karakter -> poeng. Kun A-E teller i forventet poeng."""

LETTER_THRESHOLDS: list[tuple[float, str]] = [
    (4.5, "A"), (3.5, "B"), (2.5, "C"), (1.5, "D"), (0.0, "E"),
]
"""For å oversette et snitt (1-5) til nærmeste bokstav."""

SEMESTER_VAAR = "1"   # DBH: Semester=1 -> vår
SEMESTER_HOST = "3"   # DBH: Semester=3 -> høst
SEMESTER_TYPE_NAVN = {SEMESTER_VAAR: "vår", SEMESTER_HOST: "høst"}

DEFAULT_INSTITUSJON = "1240"   # NHH = Norges handelshøyskole (DBH-kode 1240)
DBH_DATA_URL = "https://dbh.hkdir.no/api/Tabeller/hentJSONTabellData"
DBH_META_URL = "https://dbh.hkdir.no/api/Tabeller/Tabell"
TABELL_ID = 308

LOW_DATA_THRESHOLD = 20   # n_AE < 20 -> "lavt datagrunnlag"

# DBH-kolonnenavn (norske, med æøå)
COL_INST = "Institusjonskode"
COL_EMNE = "Emnekode"
COL_AAR = "Årstall"
COL_SEM = "Semester"
COL_KAR = "Karakter"
COL_ANT = "Antall kandidater totalt"
COL_AVD = "Avdelingskode"        # institutt/fakultet ved institusjonen
COL_AVDNAVN = "Avdelingsnavn"


# --------------------------------------------------------------------------- #
# 1. Datahenting fra DBH
# --------------------------------------------------------------------------- #
class DBHError(RuntimeError):
    """Feil ved kommunikasjon med DBH-API-et."""


def _post_json(url: str, payload: dict, timeout: int = 60, retries: int = 3) -> Optional[list[dict]]:
    """POST en payload til DBH og returner parset JSON (liste av rader).

    Returnerer ``None`` ved HTTP 204 (tomt resultat). Kaster :class:`DBHError`
    ved andre feil etter ``retries`` forsøk.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 204:
                    return None
                body = resp.read().decode("utf-8")
                if not body.strip():
                    return None
                return json.loads(body)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read().decode("utf-8", "replace")).get("detail", "")
            except Exception:  # noqa: BLE001
                pass
            # 4xx er ikke verdt å prøve på nytt; 5xx kan være forbigående
            if 400 <= exc.code < 500:
                raise DBHError(f"DBH HTTP {exc.code}: {detail or exc.reason}") from exc
            last_err = DBHError(f"DBH HTTP {exc.code}: {detail or exc.reason}")
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = DBHError(f"Nettverksfeil mot DBH: {exc}")
        time.sleep(1.5 * (attempt + 1))
    raise DBHError(f"DBH-kall feilet etter {retries} forsøk: {last_err}")


def _cache_path(cache_dir: Path, institusjon: str, year: str) -> Path:
    # v2: inkluderer Avdelingskode/Avdelingsnavn (fakultet/institutt)
    return cache_dir / f"grades_v2_{institusjon}_{year}.parquet"


def fetch_year(
    institusjon: str,
    year: str,
    cache_dir: Path = Path("./cache"),
    use_cache: bool = True,
) -> pd.DataFrame:
    """Hent rå karakterdata for én institusjon og ett år fra DBH (tabell 308).

    Cacher resultatet som parquet i ``cache_dir`` slik at gjentatte kjøringer ikke
    spør API-et på nytt. Kolonner: Institusjonskode, Emnekode, Årstall, Semester,
    Karakter, antall (int).
    """
    cache_dir = Path(cache_dir)
    path = _cache_path(cache_dir, institusjon, year)
    if use_cache and path.exists():
        return pd.read_parquet(path)

    payload = {
        "tabell_id": TABELL_ID,
        "api_versjon": 1,
        "statuslinje": "N",
        "kodetekst": "J",   # J -> få med Avdelingsnavn (fakultet/institutt)
        "desimal_separator": ".",
        # MERK: bruk groupBy, ikke variabler["*"] — summeringskolonner kommer automatisk.
        "groupBy": [COL_INST, COL_AVD, COL_EMNE, COL_AAR, COL_SEM, COL_KAR],
        "sortBy": [COL_INST],
        "filter": [
            {"variabel": COL_INST, "selection": {"filter": "item", "values": [institusjon]}},
            {"variabel": COL_AAR, "selection": {"filter": "item", "values": [year]}},
        ],
    }
    rows = _post_json(DBH_DATA_URL, payload)
    cols = [COL_INST, COL_AVD, COL_AVDNAVN, COL_EMNE, COL_AAR, COL_SEM, COL_KAR, "antall"]
    if not rows:
        df = pd.DataFrame(columns=cols)
    else:
        df = pd.DataFrame(rows)
        df = df.rename(columns={COL_ANT: "antall"})
        for col in cols:
            if col not in df.columns:
                df[col] = None
        df = df[cols]
        df["antall"] = pd.to_numeric(df["antall"], errors="coerce").fillna(0).astype(int)
        df[COL_SEM] = df[COL_SEM].astype(str)
        df[COL_KAR] = df[COL_KAR].astype(str).str.strip()
        df[COL_AVD] = df[COL_AVD].astype(str).str.strip()
        df[COL_AVDNAVN] = df[COL_AVDNAVN].fillna("").astype(str).str.strip()

    cache_dir.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)
    return df


def fetch_grades(
    institusjon: str,
    years: Iterable[str],
    cache_dir: Path = Path("./cache"),
    use_cache: bool = True,
) -> pd.DataFrame:
    """Hent og slå sammen rå karakterdata over flere år."""
    frames = [fetch_year(institusjon, str(y), cache_dir, use_cache) for y in years]
    if not frames:
        return pd.DataFrame(columns=[COL_INST, COL_AVD, COL_AVDNAVN, COL_EMNE,
                                     COL_AAR, COL_SEM, COL_KAR, "antall"])
    return pd.concat(frames, ignore_index=True)


def fetch_institutions(
    year: str,
    cache_dir: Path = Path("./cache"),
    use_cache: bool = True,
) -> dict[str, str]:
    """Hent institusjonskode -> institusjonsnavn for alle som har data i tabell 308
    et gitt år. Cachet lokalt. Returnerer tom dict ved feil/ingen data."""
    cache_dir = Path(cache_dir)
    path = cache_dir / f"institusjoner_{year}.parquet"
    if use_cache and path.exists():
        df = pd.read_parquet(path)
        return dict(zip(df["kode"].astype(str), df["navn"].astype(str)))

    payload = {
        "tabell_id": TABELL_ID,
        "api_versjon": 1,
        "statuslinje": "N",
        "kodetekst": "J",
        "desimal_separator": ".",
        "groupBy": [COL_INST],
        "sortBy": [COL_INST],
        "filter": [
            {"variabel": COL_AAR, "selection": {"filter": "item", "values": [str(year)]}},
        ],
    }
    try:
        rows = _post_json(DBH_DATA_URL, payload)
    except DBHError:
        return {}
    if not rows:
        return {}
    out: dict[str, str] = {}
    for r in rows:
        kode = str(r.get(COL_INST, "")).strip()
        navn = str(r.get("Institusjonsnavn", "") or "").strip()
        if kode:
            out[kode] = navn or kode
    cache_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"kode": list(out), "navn": list(out.values())}).to_parquet(path, index=False)
    return out


def fetch_faculties(
    institusjon: str,
    year: str,
    cache_dir: Path = Path("./cache"),
    use_cache: bool = True,
) -> dict[str, str]:
    """Hent avdelingskode -> avdelingsnavn (institutt/fakultet) for en institusjon
    et gitt år. Cachet. Tom dict ved feil/ingen data."""
    cache_dir = Path(cache_dir)
    path = cache_dir / f"avdelinger_{institusjon}_{year}.parquet"
    if use_cache and path.exists():
        df = pd.read_parquet(path)
        return dict(zip(df["kode"].astype(str), df["navn"].astype(str)))

    payload = {
        "tabell_id": TABELL_ID,
        "api_versjon": 1,
        "statuslinje": "N",
        "kodetekst": "J",
        "desimal_separator": ".",
        "groupBy": [COL_INST, COL_AVD],
        "sortBy": [COL_INST],
        "filter": [
            {"variabel": COL_INST, "selection": {"filter": "item", "values": [str(institusjon)]}},
            {"variabel": COL_AAR, "selection": {"filter": "item", "values": [str(year)]}},
        ],
    }
    try:
        rows = _post_json(DBH_DATA_URL, payload)
    except DBHError:
        return {}
    if not rows:
        return {}
    out: dict[str, str] = {}
    for r in rows:
        kode = str(r.get(COL_AVD, "")).strip()
        navn = str(r.get(COL_AVDNAVN, "") or "").strip()
        if kode:
            out[kode] = navn or kode
    cache_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"kode": list(out), "navn": list(out.values())}).to_parquet(path, index=False)
    return out


def course_faculty_map(df: pd.DataFrame, aggregate_versions: bool = True) -> dict[str, dict[str, str]]:
    """Map basis-emnekode -> {'kode': avdelingskode, 'navn': avdelingsnavn}.

    Et emne kan i prinsippet ha kandidater under flere avdelinger; vi velger den
    avdelingen med flest kandidater (dominerende eier)."""
    if df.empty or COL_AVD not in df.columns:
        return {}
    work = df.copy()
    work["emnekode"] = work[COL_EMNE].map(base_code) if aggregate_versions else work[COL_EMNE]
    grp = (work.groupby(["emnekode", COL_AVD, COL_AVDNAVN])["antall"].sum()
           .reset_index().sort_values("antall", ascending=False))
    out: dict[str, dict[str, str]] = {}
    for _, r in grp.iterrows():
        emne = str(r["emnekode"])
        if emne not in out:
            out[emne] = {"kode": str(r[COL_AVD]), "navn": str(r[COL_AVDNAVN])}
    return out


def courses_in_faculties(
    df: pd.DataFrame, avdkoder: Iterable[str], aggregate_versions: bool = True
) -> set[str]:
    """Sett av basis-emnekoder som hører til de gitte avdelingene (dominerende eier)."""
    koder = {str(a) for a in avdkoder}
    if not koder:
        return set()
    fmap = course_faculty_map(df, aggregate_versions)
    return {emne for emne, fac in fmap.items() if fac["kode"] in koder}


def recent_years(n: int, current_year: int) -> list[str]:
    """De ``n`` siste hele årene før (og med) ``current_year - 1``.

    Vi tar ikke med inneværende år siden karakterdata for det typisk ikke er
    komplett ennå. ``current_year`` sendes inn eksplisitt (ingen skjult klokke).
    """
    last_complete = current_year - 1
    return [str(y) for y in range(last_complete - n + 1, last_complete + 1)]


# --------------------------------------------------------------------------- #
# 2. Emnekode-hjelpere
# --------------------------------------------------------------------------- #
_VERSION_SUFFIX = re.compile(r"-\d+$")


def base_code(emnekode: str) -> str:
    """Fjern versjonssuffiks: 'ACC420N-1' -> 'ACC420N'."""
    return _VERSION_SUFFIX.sub("", str(emnekode)).strip()


def code_prefix(emnekode: str) -> str:
    """Bokstavprefikset i en emnekode: 'FIE400' -> 'FIE', 'ACC420N' -> 'ACC'."""
    m = re.match(r"[A-Za-zÆØÅæøå]+", base_code(emnekode))
    return m.group(0).upper() if m else ""


def semestertype(termin: str) -> str:
    """'2026H' -> '3' (høst), '2027V' -> '1' (vår)."""
    t = termin.strip().upper()
    if t.endswith("H"):
        return SEMESTER_HOST
    if t.endswith("V"):
        return SEMESTER_VAAR
    raise ValueError(f"Ugyldig termin '{termin}': må slutte på V (vår) eller H (høst)")


# --------------------------------------------------------------------------- #
# 3. Aggregering / beregning
# --------------------------------------------------------------------------- #
def _expected_points(counts: dict[str, float]) -> tuple[float, int, float]:
    """Returner (forventet_poeng, n_AE, vektet_standardavvik) for en A-E-fordeling.

    ``counts`` mapper karakter -> antall. Kun A-E brukes. Vektet standardavvik er
    populasjons-std av poengfordelingen. Hvis n_AE == 0 returneres (nan, 0, nan).
    """
    n_ae = sum(counts.get(g, 0) for g in GRADE_POINTS)
    if n_ae <= 0:
        return math.nan, 0, math.nan
    mean = sum(GRADE_POINTS[g] * counts.get(g, 0) for g in GRADE_POINTS) / n_ae
    var = sum(counts.get(g, 0) * (GRADE_POINTS[g] - mean) ** 2 for g in GRADE_POINTS) / n_ae
    return mean, int(n_ae), math.sqrt(var)


def _counts_from(df: pd.DataFrame) -> dict[str, int]:
    """Summer antall per karakter i en (allerede filtrert) dataframe."""
    grp = df.groupby(COL_KAR)["antall"].sum()
    return {str(k): int(v) for k, v in grp.items()}


def compute_course_stats(df: pd.DataFrame, aggregate_versions: bool = True) -> pd.DataFrame:
    """Aggregert statistikk per emne (over alle valgte år, begge semestre) — §4A.

    Kolonner: emnekode, forventet_poeng, n_AE, andel_A, andel_AB, standardfeil,
    lavt_datagrunnlag.
    """
    if df.empty:
        return pd.DataFrame(
            columns=["emnekode", "forventet_poeng", "n_AE", "andel_A", "andel_AB",
                     "standardfeil", "lavt_datagrunnlag"]
        )
    work = df.copy()
    work["emnekode"] = work[COL_EMNE].map(base_code) if aggregate_versions else work[COL_EMNE]
    out = []
    for emne, sub in work.groupby("emnekode"):
        counts = _counts_from(sub)
        mean, n_ae, std = _expected_points(counts)
        andel_a = counts.get("A", 0) / n_ae if n_ae else math.nan
        andel_ab = (counts.get("A", 0) + counts.get("B", 0)) / n_ae if n_ae else math.nan
        stderr = std / math.sqrt(n_ae) if n_ae else math.nan
        out.append({
            "emnekode": emne,
            "forventet_poeng": mean,
            "n_AE": n_ae,
            "andel_A": andel_a,
            "andel_AB": andel_ab,
            "standardfeil": stderr,
            "lavt_datagrunnlag": bool(n_ae < LOW_DATA_THRESHOLD),
        })
    return pd.DataFrame(out).sort_values("forventet_poeng", ascending=False, ignore_index=True)


def compute_course_semester_stats(df: pd.DataFrame, aggregate_versions: bool = True) -> pd.DataFrame:
    """Statistikk per emne x semestertype (vår/høst) — §4B.

    Kolonner: emnekode, forventet_poeng_vår, n_AE_vår, lav_vår,
    forventet_poeng_høst, n_AE_høst, lav_høst. NaN der semestertypen mangler data.
    """
    cols = ["emnekode",
            "forventet_poeng_vår", "n_AE_vår", "lav_vår",
            "forventet_poeng_høst", "n_AE_høst", "lav_høst"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    work = df.copy()
    work["emnekode"] = work[COL_EMNE].map(base_code) if aggregate_versions else work[COL_EMNE]
    out = []
    for emne, sub in work.groupby("emnekode"):
        row: dict[str, object] = {"emnekode": emne}
        for sem, navn in ((SEMESTER_VAAR, "vår"), (SEMESTER_HOST, "høst")):
            counts = _counts_from(sub[sub[COL_SEM] == sem])
            mean, n_ae, _ = _expected_points(counts)
            row[f"forventet_poeng_{navn}"] = mean
            row[f"n_AE_{navn}"] = n_ae
            row[f"lav_{navn}"] = bool(0 < n_ae < LOW_DATA_THRESHOLD)
        out.append(row)
    return pd.DataFrame(out, columns=cols)


def points_lookup(sem_stats: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Bygg oppslag emnekode -> {'1': poeng_vår, '3': poeng_høst} (kun der data finnes)."""
    lut: dict[str, dict[str, float]] = {}
    for _, r in sem_stats.iterrows():
        d: dict[str, float] = {}
        if r["n_AE_vår"] and not _isnan(r["forventet_poeng_vår"]):
            d[SEMESTER_VAAR] = float(r["forventet_poeng_vår"])
        if r["n_AE_høst"] and not _isnan(r["forventet_poeng_høst"]):
            d[SEMESTER_HOST] = float(r["forventet_poeng_høst"])
        lut[str(r["emnekode"])] = d
    return lut


def _isnan(x: object) -> bool:
    try:
        return math.isnan(float(x))
    except (TypeError, ValueError):
        return True


def points_to_letter(points: float) -> str:
    """Oversett et snitt (1-5) til nærmeste bokstavkarakter."""
    if _isnan(points):
        return "-"
    for thr, letter in LETTER_THRESHOLDS:
        if points >= thr:
            return letter
    return "E"


# --------------------------------------------------------------------------- #
# 4. Optimalisering (ILP)
# --------------------------------------------------------------------------- #
@dataclass
class RequirementGroup:
    """Krav om å ta minst ``min_count`` fag fra en gruppe emner (f.eks. NHH sitt
    ERS-krav: minst ett fag fra Ethics, Responsibility and Sustainability).

    Gruppemedlemmene teller som valgfag (mot N og mot snittet). Obligatoriske fag
    som tilfeldigvis er medlemmer dekker også kravet.
    """
    name: str
    codes: list[str]
    min_count: int = 1


@dataclass
class Placement:
    """Ett fag plassert i én termin."""
    emnekode: str
    termin: str
    semestertype: str
    forventet_poeng: float
    obligatorisk: bool
    krav_gruppe: Optional[str] = None   # navn på krav-gruppe faget dekker, hvis noe


@dataclass
class OptimizationResult:
    feasible: bool
    placements: list[Placement] = field(default_factory=list)
    total_points: float = 0.0          # sum over alle fag som teller (har poeng)
    n_courses_scored: int = 0          # antall fag med gyldig poeng (for snitt)
    valgte_valgfag: list[str] = field(default_factory=list)
    message: str = ""
    method: str = "ilp"

    @property
    def snitt(self) -> float:
        return self.total_points / self.n_courses_scored if self.n_courses_scored else math.nan


def _valid_termins(
    emne: str, lut: dict[str, dict[str, float]], termins: list[str],
    assume_available_if_no_data: bool,
) -> list[str]:
    """Hvilke terminer kan emnet plasseres i (har data for semestertypen)?"""
    pts = lut.get(emne, {})
    if not pts:
        return list(termins) if assume_available_if_no_data else []
    return [t for t in termins if semestertype(t) in pts]


def diagnose_infeasible(
    obligatoriske: list[str],
    valgfag: list[str],
    n_total: int,
    termins: list[str],
    capacity: dict[str, int],
    lut: dict[str, dict[str, float]],
    assume_available_if_no_data: bool = True,
    requirement_groups: Optional[list[RequirementGroup]] = None,
) -> Optional[str]:
    """Returner en lesbar diagnose hvis problemet åpenbart er infeasibelt, ellers None."""
    requirement_groups = requirement_groups or []
    oblig_set = set(obligatoriske)
    n_valgfag = n_total - len(obligatoriske)
    if n_valgfag < 0:
        return (f"Antall obligatoriske fag ({len(obligatoriske)}) er større enn totalt "
                f"antall fag N={n_total}.")
    total_cap = sum(capacity.get(t, 0) for t in termins)
    if total_cap < n_total:
        return (f"For lite total kapasitet: sum av kapasitet over terminene er {total_cap}, "
                f"men du skal ta {n_total} fag. Øk kapasiteten eller legg til en termin.")
    for o in obligatoriske:
        if not _valid_termins(o, lut, termins, assume_available_if_no_data):
            navn = lut.get(o, {})
            return (f"Obligatorisk fag '{o}' har ingen gyldig termin: det finnes ikke "
                    f"karakterdata for noen av terminenes semestertyper "
                    f"(tilgjengelige typer i data: {sorted(navn) or 'ingen'}).")
    placeable_valgfag = [c for c in valgfag
                         if _valid_termins(c, lut, termins, assume_available_if_no_data)]
    if len(placeable_valgfag) < n_valgfag:
        return (f"For få plasserbare valgfag: trenger {n_valgfag}, men bare "
                f"{len(placeable_valgfag)} av kandidatene har data for en tilgjengelig "
                f"semestertype.")
    # sjekk semestertype-kapasitet for fag som er låst til én type
    for stype, navn in SEMESTER_TYPE_NAVN.items():
        cap_type = sum(capacity.get(t, 0) for t in termins if semestertype(t) == stype)
        forced = [o for o in obligatoriske
                  if set(_valid_termins(o, lut, termins, assume_available_if_no_data))
                  and all(semestertype(t) == stype
                          for t in _valid_termins(o, lut, termins, assume_available_if_no_data))]
        if len(forced) > cap_type:
            return (f"For mange obligatoriske fag låst til {navn}: {len(forced)} fag kan kun "
                    f"tas om {navn}, men samlet kapasitet i {navn}-terminer er {cap_type}.")
    # krav-grupper: nok plasserbare medlemmer, og nok valgfag-plasser til å dekke kravene
    total_group_need = 0
    for g in requirement_groups:
        members = set(g.codes)
        oblig_members = members & oblig_set
        placeable = [c for c in members
                     if _valid_termins(c, lut, termins, assume_available_if_no_data)]
        if len(placeable) < g.min_count:
            return (f"Krav-gruppen '{g.name}' krever {g.min_count} fag, men bare "
                    f"{len(placeable)} av medlemmene har data for en tilgjengelig "
                    f"semestertype.")
        total_group_need += max(0, g.min_count - len(oblig_members))
    if total_group_need > n_valgfag:
        return (f"Krav-gruppene krever til sammen {total_group_need} valgfag-plasser, men "
                f"du har bare {n_valgfag} valgfag-plasser (N − obligatoriske). Øk N.")
    return None


def optimize(
    obligatoriske: list[str],
    valgfag: list[str],
    n_total: int,
    termins: list[str],
    capacity: dict[str, int],
    lut: dict[str, dict[str, float]],
    assume_available_if_no_data: bool = True,
    use_ilp: bool = True,
    requirement_groups: Optional[list[RequirementGroup]] = None,
    ekskluder: Optional[Iterable[str]] = None,
) -> OptimizationResult:
    """Velg valgfag og plasser alle fag i terminer slik at snittet maksimeres (§5).

    ``lut`` er oppslag emnekode -> {semestertype: forventet_poeng}.
    Fag uten data (kun mulig for obligatoriske, hvis ``assume_available_if_no_data``)
    kan plasseres hvor som helst, men bidrar ikke til snittet.

    ``requirement_groups``: liste over :class:`RequirementGroup` (f.eks. ERS-kravet).
    Gruppemedlemmer legges automatisk til kandidat-poolen og må velges minst
    ``min_count`` ganger.

    ``ekskluder``: emnekoder som fjernes fra vurderingen (både fra poolen og fra
    krav-grupper). Da velger optimaliseringen automatisk nest beste fag i stedet.
    """
    requirement_groups = requirement_groups or []
    excl = {str(c) for c in (ekskluder or [])}
    # ekskluderte fag fjernes fra krav-gruppene også (så de ikke re-legges i poolen)
    if excl:
        requirement_groups = [RequirementGroup(g.name, [c for c in g.codes if c not in excl],
                                               g.min_count) for g in requirement_groups]
    # slå sammen gruppemedlemmer inn i valgfag-poolen (uten obligatoriske, uten duplikater)
    oblig_set = set(obligatoriske)
    merged: list[str] = []
    seen: set[str] = set()
    for c in list(valgfag) + [c for g in requirement_groups for c in g.codes]:
        if c not in oblig_set and c not in seen and c not in excl:
            merged.append(c)
            seen.add(c)
    valgfag = merged

    diag = diagnose_infeasible(obligatoriske, valgfag, n_total, termins, capacity, lut,
                               assume_available_if_no_data, requirement_groups)
    if diag is not None:
        return OptimizationResult(feasible=False, message=diag)

    if use_ilp:
        try:
            return _optimize_ilp(obligatoriske, valgfag, n_total, termins, capacity, lut,
                                 assume_available_if_no_data, requirement_groups)
        except ImportError:
            pass  # pulp ikke installert -> fallback
    return _optimize_greedy(obligatoriske, valgfag, n_total, termins, capacity, lut,
                            assume_available_if_no_data, requirement_groups)


def _points_for(emne: str, stype: str, lut: dict[str, dict[str, float]]) -> Optional[float]:
    """Forventet poeng for emnet i en semestertype, eller None hvis ingen data."""
    return lut.get(emne, {}).get(stype)


def _optimize_ilp(
    obligatoriske: list[str], valgfag: list[str], n_total: int, termins: list[str],
    capacity: dict[str, int], lut: dict[str, dict[str, float]],
    assume_available_if_no_data: bool,
    requirement_groups: Optional[list[RequirementGroup]] = None,
) -> OptimizationResult:
    import pulp  # lokal import; ImportError fanges av optimize()
    requirement_groups = requirement_groups or []

    n_valgfag = n_total - len(obligatoriske)
    prob = pulp.LpProblem("karaktersnitt", pulp.LpMaximize)

    # beslutningsvariabler x[emne, termin]
    x: dict[tuple[str, str], "pulp.LpVariable"] = {}
    alle = [(e, True) for e in obligatoriske] + [(e, False) for e in valgfag]
    for emne, _oblig in alle:
        for t in _valid_termins(emne, lut, termins, assume_available_if_no_data):
            x[(emne, t)] = pulp.LpVariable(f"x_{emne}_{t}", cat="Binary")

    # objektiv: sum poeng * x (fag uten data bidrar 0)
    prob += pulp.lpSum(
        (_points_for(emne, semestertype(t), lut) or 0.0) * var
        for (emne, t), var in x.items()
    )

    # 1. hvert obligatorisk fag nøyaktig én gang
    for o in obligatoriske:
        vars_o = [x[(o, t)] for t in termins if (o, t) in x]
        prob += pulp.lpSum(vars_o) == 1, f"oblig_{o}"

    # 3. hvert valgfag høyst én gang
    for c in valgfag:
        vars_c = [x[(c, t)] for t in termins if (c, t) in x]
        if vars_c:
            prob += pulp.lpSum(vars_c) <= 1, f"valg_{c}"

    # 2. antall valgte valgfag == n_valgfag
    prob += pulp.lpSum(x[(c, t)] for c in valgfag for t in termins if (c, t) in x) == n_valgfag, "antall_valgfag"

    # 4. kapasitet per termin
    for t in termins:
        vars_t = [var for (emne, tt), var in x.items() if tt == t]
        prob += pulp.lpSum(vars_t) <= capacity.get(t, 0), f"kap_{t}"

    # 5. krav-grupper: minst min_count fag fra gruppen (obligatoriske medlemmer teller med)
    for gi, g in enumerate(requirement_groups):
        members = [x[(e, t)] for e in g.codes for t in termins if (e, t) in x]
        if members:
            prob += pulp.lpSum(members) >= g.min_count, f"krav_{gi}"

    status = prob.solve(pulp.PULP_CBC_CMD(msg=False))
    if pulp.LpStatus[status] != "Optimal":
        return OptimizationResult(
            feasible=False,
            message=f"Løseren fant ingen gyldig løsning (status: {pulp.LpStatus[status]}).",
        )

    placements: list[Placement] = []
    oblig_set = set(obligatoriske)
    for (emne, t), var in x.items():
        if var.value() and round(var.value()) == 1:
            stype = semestertype(t)
            pts = _points_for(emne, stype, lut)
            placements.append(Placement(
                emnekode=emne, termin=t, semestertype=stype,
                forventet_poeng=pts if pts is not None else math.nan,
                obligatorisk=emne in oblig_set,
            ))
    return _build_result(placements, valgfag, method="ilp",
                         requirement_groups=requirement_groups)


def _optimize_greedy(
    obligatoriske: list[str], valgfag: list[str], n_total: int, termins: list[str],
    capacity: dict[str, int], lut: dict[str, dict[str, float]],
    assume_available_if_no_data: bool,
    requirement_groups: Optional[list[RequirementGroup]] = None,
) -> OptimizationResult:
    """Grådig fallback: plasser obligatoriske i beste ledige termin, fyll så med
    de beste valgfagene. ILP er å foretrekke; dette er kun en nødløsning."""
    n_valgfag = n_total - len(obligatoriske)
    cap_left = dict(capacity)
    placements: list[Placement] = []

    def best_termin(emne: str) -> Optional[tuple[str, float]]:
        cand = []
        for t in _valid_termins(emne, lut, termins, assume_available_if_no_data):
            if cap_left.get(t, 0) > 0:
                pts = _points_for(emne, semestertype(t), lut)
                cand.append((t, pts if pts is not None else -1.0))
        if not cand:
            return None
        return max(cand, key=lambda z: z[1])

    oblig_set = set(obligatoriske)
    for o in obligatoriske:
        bt = best_termin(o)
        if bt is None:
            return OptimizationResult(
                feasible=False,
                message=f"Grådig: fant ikke ledig gyldig termin for obligatorisk '{o}'.")
        t, _ = bt
        cap_left[t] -= 1
        stype = semestertype(t)
        pts = _points_for(o, stype, lut)
        placements.append(Placement(o, t, stype, pts if pts is not None else math.nan, True))

    requirement_groups = requirement_groups or []

    def best_possible(c: str) -> float:
        if not _valid_termins(c, lut, termins, assume_available_if_no_data):
            return -1.0
        return max((_points_for(c, semestertype(t), lut) or -1.0) for t in termins)

    chosen: set[str] = set()
    valgt = 0

    def place(c: str) -> bool:
        nonlocal valgt
        bt = best_termin(c)
        if bt is None:
            return False
        t, _ = bt
        cap_left[t] -= 1
        stype = semestertype(t)
        pts = _points_for(c, stype, lut)
        placements.append(Placement(c, t, stype, pts if pts is not None else math.nan, False))
        chosen.add(c)
        valgt += 1
        return True

    # 1) dekk krav-grupper først (obligatoriske medlemmer teller allerede med)
    for g in requirement_groups:
        members = set(g.codes)
        have = sum(1 for p in placements if p.emnekode in members)
        candidates = sorted((c for c in members if c not in oblig_set and c not in chosen),
                            key=best_possible, reverse=True)
        for c in candidates:
            if have >= g.min_count or valgt >= n_valgfag:
                break
            if place(c):
                have += 1
        if have < g.min_count:
            return OptimizationResult(
                feasible=False,
                message=f"Grådig: klarte ikke dekke krav-gruppen '{g.name}'.")

    # 2) fyll resten med de beste gjenværende valgfagene
    ranked = sorted((c for c in valgfag if c not in chosen), key=best_possible, reverse=True)
    for c in ranked:
        if valgt >= n_valgfag:
            break
        place(c)

    if valgt < n_valgfag:
        return OptimizationResult(
            feasible=False,
            message=f"Grådig: fikk bare plass til {valgt} av {n_valgfag} valgfag.")
    return _build_result(placements, valgfag, method="greedy",
                         requirement_groups=requirement_groups)


def _build_result(placements: list[Placement], valgfag: list[str], method: str,
                  requirement_groups: Optional[list[RequirementGroup]] = None) -> OptimizationResult:
    # tag hvert fag med en krav-gruppe det dekker (første matchende gruppe)
    for g in requirement_groups or []:
        members = set(g.codes)
        for p in placements:
            if p.krav_gruppe is None and p.emnekode in members:
                p.krav_gruppe = g.name
    scored = [p for p in placements if not _isnan(p.forventet_poeng)]
    total = sum(p.forventet_poeng for p in scored)
    valgfag_set = set(valgfag)
    valgte = sorted(p.emnekode for p in placements if p.emnekode in valgfag_set)
    return OptimizationResult(
        feasible=True,
        placements=placements,
        total_points=total,
        n_courses_scored=len(scored),
        valgte_valgfag=valgte,
        method=method,
    )


# --------------------------------------------------------------------------- #
# 5. Sensitivitet
# --------------------------------------------------------------------------- #
@dataclass
class SwapSuggestion:
    inn: str
    forventet_poeng_inn: float
    ut: str
    forventet_poeng_ut: float
    snitt_endring: float


def course_swap_sensitivity(
    result: OptimizationResult,
    valgfag: list[str],
    lut: dict[str, dict[str, float]],
    termins: list[str],
    top_k: int = 5,
    requirement_groups: Optional[list[RequirementGroup]] = None,
    ekskluder: Optional[Iterable[str]] = None,
) -> list[SwapSuggestion]:
    """De ``top_k`` nest-beste valgfagene som ikke kom med, og hvor mye snittet
    ville endret seg ved å bytte dem inn mot det svakeste valgte valgfaget.

    Forenklet: sammenligner beste tilgjengelige poeng for kandidaten mot det
    svakest scorende valgte valgfaget (semesterplassering kan i praksis gi litt
    annet utslag, men dette gir riktig fortegn og størrelsesorden på «tettheten»).
    Et valgt fag som er eneste dekning for en krav-gruppe regnes ikke som byttbart
    (å bytte det ut ville bryte kravet)."""
    if not result.feasible or result.n_courses_scored == 0:
        return []
    requirement_groups = requirement_groups or []
    valgte = set(result.valgte_valgfag)

    def best_pts(emne: str) -> float:
        d = lut.get(emne, {})
        vals = [v for v in d.values()]
        return max(vals) if vals else math.nan

    # fag som er «låst» fordi de er nødvendige for å oppfylle en krav-gruppe
    locked: set[str] = set()
    chosen_all = {p.emnekode for p in result.placements}
    for g in requirement_groups:
        members_chosen = [c for c in chosen_all if c in set(g.codes)]
        if len(members_chosen) <= g.min_count:
            locked.update(members_chosen)

    chosen_scored = [(c, best_pts(c)) for c in valgte
                     if not _isnan(best_pts(c)) and c not in locked]
    if not chosen_scored:
        return []
    weakest, weakest_pts = min(chosen_scored, key=lambda z: z[1])

    # kandidater som kan byttes inn: ikke valgt, ikke ekskludert.
    excl = {str(c) for c in (ekskluder or [])}
    candidates = [(c, best_pts(c)) for c in valgfag
                  if c not in valgte and c not in excl and not _isnan(best_pts(c))]
    candidates.sort(key=lambda z: z[1], reverse=True)

    n = result.n_courses_scored
    out: list[SwapSuggestion] = []
    for c, pts in candidates[:top_k]:
        delta_snitt = (pts - weakest_pts) / n
        out.append(SwapSuggestion(
            inn=c, forventet_poeng_inn=pts,
            ut=weakest, forventet_poeng_ut=weakest_pts,
            snitt_endring=delta_snitt,
        ))
    return out


@dataclass
class CapacityMargin:
    termin: str
    snitt_baseline: float
    snitt_ny: float
    snitt_endring: float
    n_okt: bool   # ble N også økt med 1?


def capacity_sensitivity(
    obligatoriske: list[str],
    valgfag: list[str],
    n_total: int,
    termins: list[str],
    capacity: dict[str, int],
    lut: dict[str, dict[str, float]],
    baseline: OptimizationResult,
    increase_n: bool = False,
    assume_available_if_no_data: bool = True,
    use_ilp: bool = True,
    requirement_groups: Optional[list[RequirementGroup]] = None,
    ekskluder: Optional[Iterable[str]] = None,
) -> list[CapacityMargin]:
    """Marginalanalyse: for hver termin, øk kapasiteten der med 1 og rapporter
    endring i forventet totalsnitt.

    ``increase_n=False``: N holdes fast (kun omfordeling av fag mellom terminer).
    ``increase_n=True``: N økes med 1 (du tar ett fag til), så ekstra plass faktisk
    fylles. Snittendringen kan da bli negativ hvis det ekstra faget drar ned.
    """
    base_snitt = baseline.snitt if baseline.feasible else math.nan
    out: list[CapacityMargin] = []
    for t in termins:
        new_cap = dict(capacity)
        new_cap[t] = new_cap.get(t, 0) + 1
        new_n = n_total + 1 if increase_n else n_total
        res = optimize(obligatoriske, valgfag, new_n, termins, new_cap, lut,
                       assume_available_if_no_data, use_ilp, requirement_groups, ekskluder)
        new_snitt = res.snitt if res.feasible else math.nan
        delta = (new_snitt - base_snitt) if not (_isnan(new_snitt) or _isnan(base_snitt)) else math.nan
        out.append(CapacityMargin(
            termin=t, snitt_baseline=base_snitt, snitt_ny=new_snitt,
            snitt_endring=delta, n_okt=increase_n,
        ))
    out.sort(key=lambda c: (math.isnan(c.snitt_endring), -(c.snitt_endring if not math.isnan(c.snitt_endring) else 0)))
    return out


# --------------------------------------------------------------------------- #
# 6. Output-hjelpere
# --------------------------------------------------------------------------- #
def plan_dataframe(
    result: OptimizationResult,
    course_stats: Optional[pd.DataFrame] = None,
    name_map: Optional[dict[str, str]] = None,
) -> pd.DataFrame:
    """Lag en rad-per-fag dataframe over planen (for visning/eksport)."""
    rows = []
    stats_lut = {}
    if course_stats is not None and not course_stats.empty:
        stats_lut = course_stats.set_index("emnekode").to_dict("index")
    nmap = name_map or {}
    for p in sorted(result.placements, key=lambda z: (z.termin, not z.obligatorisk, z.emnekode)):
        s = stats_lut.get(p.emnekode, {})
        rows.append({
            "termin": p.termin,
            "semestertype": SEMESTER_TYPE_NAVN[p.semestertype],
            "emnekode": p.emnekode,
            "emnenavn": nmap.get(p.emnekode, ""),
            "type": "obligatorisk" if p.obligatorisk else "valgfag",
            "krav_gruppe": p.krav_gruppe or "",
            "forventet_poeng": p.forventet_poeng,
            "n_AE": s.get("n_AE"),
            "andel_A": s.get("andel_A"),
            "standardfeil": s.get("standardfeil"),
            "lavt_datagrunnlag": s.get("lavt_datagrunnlag"),
        })
    return pd.DataFrame(rows)


def semester_summary(result: OptimizationResult) -> pd.DataFrame:
    """Ett rad per termin: fag som ligger der + forventet snitt for terminen."""
    rows = []
    by_termin: dict[str, list[Placement]] = {}
    for p in result.placements:
        by_termin.setdefault(p.termin, []).append(p)
    for termin in sorted(by_termin):
        ps = by_termin[termin]
        scored = [p.forventet_poeng for p in ps if not _isnan(p.forventet_poeng)]
        rows.append({
            "termin": termin,
            "semestertype": SEMESTER_TYPE_NAVN[semestertype(termin)],
            "antall_fag": len(ps),
            "obligatoriske": ", ".join(sorted(p.emnekode for p in ps if p.obligatorisk)),
            "valgfag": ", ".join(sorted(p.emnekode for p in ps if not p.obligatorisk)),
            "forventet_snitt": sum(scored) / len(scored) if scored else math.nan,
        })
    return pd.DataFrame(rows)


def export_plan(result: OptimizationResult, path: str | Path,
                course_stats: Optional[pd.DataFrame] = None,
                name_map: Optional[dict[str, str]] = None) -> Path:
    """Eksporter planen til CSV eller XLSX (bestemt av filendelsen)."""
    path = Path(path)
    df = plan_dataframe(result, course_stats, name_map)
    if path.suffix.lower() in (".xlsx", ".xls"):
        with pd.ExcelWriter(path) as xl:
            df.to_excel(xl, sheet_name="Plan", index=False)
            semester_summary(result).to_excel(xl, sheet_name="Semestre", index=False)
    else:
        df.to_csv(path, index=False, encoding="utf-8-sig")
    return path


def suggest_pool(
    df: pd.DataFrame,
    prefixes: Optional[Iterable[str]] = None,
    avdkoder: Optional[Iterable[str]] = None,
    aggregate_versions: bool = True,
) -> list[str]:
    """Foreslå en valgfag-pool fra datasettet.

    Filtrer på bokstavprefiks (``prefixes``) og/eller fakultet/institutt
    (``avdkoder``). Hvis ingen av delene er gitt, returneres alle emner.
    """
    if df.empty:
        return []
    codes = set(df[COL_EMNE].map(base_code)) if aggregate_versions else set(df[COL_EMNE])
    if prefixes:
        pref = {p.upper() for p in prefixes}
        codes = {c for c in codes if code_prefix(c) in pref}
    if avdkoder:
        codes &= courses_in_faculties(df, avdkoder, aggregate_versions)
    return sorted(codes)


def load_course_names(
    paths: Optional[Iterable[str | Path]] = None,
    cache_dir: str | Path = "./cache",
) -> dict[str, str]:
    """Les emnekode -> emnenavn fra en lokal CSV, hvis den finnes.

    DBH tabell 308 inneholder IKKE emnenavn (feltet er alltid tomt), så navn må
    komme fra en lokal fil. Format: to kolonner ``emnekode`` og ``navn``/``emnenavn``,
    separert med ';' eller ','. Emnekoder normaliseres til basiskode (uten -N).
    Leter i oppgitte stier, deretter ``./emnenavn.csv`` og ``<cache>/emnenavn.csv``.
    """
    candidates: list[Path] = [Path(p) for p in (paths or [])]
    candidates += [Path("emnenavn.csv"), Path(cache_dir) / "emnenavn.csv"]
    for p in candidates:
        if not p.exists():
            continue
        try:
            raw = pd.read_csv(p, sep=None, engine="python", dtype=str)
        except Exception:  # noqa: BLE001
            continue
        cols = {c.lower().strip(): c for c in raw.columns}
        kc = cols.get("emnekode") or raw.columns[0]
        nc = cols.get("emnenavn") or cols.get("navn") or cols.get("name")
        if nc is None and len(raw.columns) > 1:
            nc = raw.columns[1]
        if nc is None:
            continue
        out: dict[str, str] = {}
        for _, r in raw.iterrows():
            code = base_code(str(r[kc]).strip())
            navn = str(r[nc]).strip()
            if code and navn and navn.lower() != "nan":
                out[code] = navn
        return out
    return {}


def verify_codes_exist(df: pd.DataFrame, codes: Iterable[str],
                       aggregate_versions: bool = True) -> tuple[list[str], list[str]]:
    """Del en liste emnekoder i (finnes_i_data, mangler). Emnekoder gjenbrukes/endres
    over tid, så dette bør sjekkes (§9)."""
    present = set(df[COL_EMNE].map(base_code)) if aggregate_versions else set(df[COL_EMNE])
    found = [c for c in codes if c in present]
    missing = [c for c in codes if c not in present]
    return found, missing


DISCLAIMER = (
    "Forbehold: Historiske karakterer predikerer ikke fremtidige resultater — "
    "vanskelighetsgrad, sensor og pensum endres. Emner med lavt datagrunnlag "
    "(n_AE < 20) gir ustabilt forventet poeng. DBH rapporterer ikke karakterer fra "
    "utvekslingsemner i utlandet. Verktøyet optimaliserer KUN for snitt og tar ikke "
    "hensyn til faglig interesse, forkunnskapskrav, timeplankollisjoner eller "
    "karriererelevans. Bruk resultatet som ett innspill, ikke en fasit."
)
