"""cli.py — kommandolinjegrensesnitt for karaktersnitt-optimalisereren.

Eksempel:
    python cli.py \
        --institusjon 1240 \
        --obligatoriske FIE400 FIE402 FIE441 \
        --n 8 \
        --prefiks FIE BUS \
        --semestre 2026H 2027V 2027H \
        --kapasitet 2026H=5 2027V=3 2027H=4 \
        --aar 3 \
        --eksport plan.xlsx
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

# Windows-konsoll bruker ofte cp1252; tving UTF-8 så æøå og tabeller vises riktig.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

import core

console = Console()


# --------------------------------------------------------------------------- #
# Argument-parsing
# --------------------------------------------------------------------------- #
def _parse_capacity(items: list[str] | None, termins: list[str], default: int) -> dict[str, int]:
    cap = {t: default for t in termins}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"Ugyldig kapasitet '{item}', forventet format TERMIN=ANTALL")
        termin, n = item.split("=", 1)
        cap[termin.strip()] = int(n)
    return cap


def _build_requirement_groups(args, df) -> list[core.RequirementGroup]:
    """Bygg krav-grupper fra --ers og --krav, og fjern koder uten data."""
    groups: list[core.RequirementGroup] = []
    if args.ers:
        found, missing = core.verify_codes_exist(df, args.ers)
        if missing:
            console.print(f"[yellow]ERS-koder uten data fjernes: {missing}[/yellow]")
        groups.append(core.RequirementGroup("ERS", found, max(1, args.ers_min)))
    for spec in args.krav or []:
        try:
            navn, mn, codes = spec.split("=", 2)
            code_list = [c.strip() for c in codes.replace(",", " ").split() if c.strip()]
        except ValueError:
            raise SystemExit(f"Ugyldig --krav '{spec}', forventet NAVN=MIN=CODE1,CODE2,...")
        found, missing = core.verify_codes_exist(df, code_list)
        if missing:
            console.print(f"[yellow]Krav '{navn}': koder uten data fjernes: {missing}[/yellow]")
        groups.append(core.RequirementGroup(navn.strip(), found, int(mn)))
    return groups


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Velg valgfag og semesterplassering som maksimerer karaktersnittet (DBH tabell 308).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--institusjon", default=core.DEFAULT_INSTITUSJON,
                   help="Institusjonskode (NHH=1240).")
    p.add_argument("--obligatoriske", nargs="*", default=[],
                   help="Emnekoder som tas uansett (basiskoder, uten versjonssuffiks).")
    p.add_argument("--n", type=int, default=None,
                   help="Totalt antall fag som skal inngå i graden.")
    p.add_argument("--pool", nargs="*", default=None,
                   help="Eksplisitt liste over kandidat-valgfag. Utelat for å bruke --prefiks.")
    p.add_argument("--prefiks", nargs="*", default=None,
                   help="Bokstavprefikser (f.eks. FIE BUS) for å foreslå pool fra alle emner.")
    p.add_argument("--avdeling", nargs="*", default=None,
                   help="Avdelingskode(r) (institutt/fakultet) som poolen avgrenses til.")
    p.add_argument("--ekskluder", nargs="*", default=None,
                   help="Emnekoder som utelates fra vurderingen (nest beste velges i stedet).")
    p.add_argument("--emnenavn-fil", default=None,
                   help="CSV (emnekode;navn) med emnenavn. DBH mangler navn, så dette er "
                        "eneste kilde. Leser ellers ./emnenavn.csv hvis den finnes.")
    p.add_argument("--list-avdelinger", action="store_true",
                   help="Skriv ut institusjonens avdelinger (institutt/fakultet) og avslutt.")
    p.add_argument("--ers", nargs="*", default=None,
                   help="ERS-gruppe: emnekoder der minst --ers-min må velges (NHH-krav).")
    p.add_argument("--ers-min", type=int, default=1,
                   help="Minste antall ERS-fag som må tas.")
    p.add_argument("--krav", action="append", default=None,
                   help="Generell krav-gruppe, format NAVN=MIN=CODE1,CODE2,... (kan gjentas).")
    p.add_argument("--semestre", nargs="+", default=None,
                   help="Ordnet liste over terminer fremover, f.eks. 2026H 2027V 2027H.")
    p.add_argument("--kapasitet", nargs="*", default=None,
                   help="Maks fag per termin, format TERMIN=ANTALL (default 4 per termin).")
    p.add_argument("--default-kapasitet", type=int, default=4,
                   help="Default kapasitet for terminer uten eksplisitt verdi.")
    p.add_argument("--aar", type=int, default=3,
                   help="Antall historiske år karakterdata baseres på.")
    p.add_argument("--gjeldende-aar", type=int, default=2026,
                   help="Årstall 'nå' (siste komplette år = dette minus 1).")
    p.add_argument("--cache", default="./cache", help="Mappe for rådata-cache.")
    p.add_argument("--ingen-cache", action="store_true", help="Ignorer cache, hent på nytt.")
    p.add_argument("--eksport", default=None, help="Skriv planen til CSV/XLSX.")
    p.add_argument("--ok-n", action="store_true",
                   help="Vis også kapasitets-marginalanalyse der N økes med 1 (ta flere fag).")
    p.add_argument("--greedy", action="store_true",
                   help="Bruk grådig heuristikk i stedet for ILP.")
    return p


# --------------------------------------------------------------------------- #
# Tabeller
# --------------------------------------------------------------------------- #
def _fmt(x: object, nd: int = 3) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def print_selected(result: core.OptimizationResult, course_stats, sem_stats,
                   name_map=None) -> None:
    sem_lut = {r["emnekode"]: r for _, r in sem_stats.iterrows()}
    stats_lut = course_stats.set_index("emnekode").to_dict("index")
    krav_lut = {p.emnekode: p.krav_gruppe for p in result.placements if p.krav_gruppe}
    nmap = name_map or {}
    table = Table(title="Valgte valgfag", header_style="bold cyan")
    for col in ["Emnekode", "Emnenavn", "Krav", "Forv. poeng", "n_AE", "Andel A", "Std.feil",
                "Vår", "Høst", "Flagg"]:
        table.add_column(col)
    for emne in result.valgte_valgfag:
        s = stats_lut.get(emne, {})
        sm = sem_lut.get(emne, {})
        flagg = "(!) lavt datagrunnlag" if s.get("lavt_datagrunnlag") else ""
        table.add_row(
            emne, nmap.get(emne, ""), krav_lut.get(emne, ""),
            _fmt(s.get("forventet_poeng")), _fmt(s.get("n_AE"), 0),
            _fmt(s.get("andel_A")), _fmt(s.get("standardfeil")),
            _fmt(sm.get("forventet_poeng_vår")), _fmt(sm.get("forventet_poeng_høst")),
            flagg,
        )
    console.print(table)


def print_plan(result: core.OptimizationResult) -> None:
    table = Table(title="Semesterplan", header_style="bold green")
    for col in ["Termin", "Type", "Antall", "Obligatoriske", "Valgfag", "Forv. snitt"]:
        table.add_column(col)
    summary = core.semester_summary(result)
    for _, r in summary.iterrows():
        table.add_row(
            r["termin"], r["semestertype"], _fmt(r["antall_fag"], 0),
            r["obligatoriske"], r["valgfag"], _fmt(r["forventet_snitt"]),
        )
    console.print(table)


def print_total(result: core.OptimizationResult) -> None:
    snitt = result.snitt
    console.print(Panel(
        f"[bold]Forventet totalsnitt:[/bold] {_fmt(snitt)} poeng  "
        f"(≈ karakter [bold]{core.points_to_letter(snitt)}[/bold])\n"
        f"Antall fag med karakterdata: {result.n_courses_scored}  ·  metode: {result.method}",
        title="Resultat", border_style="green",
    ))


def print_swap(suggestions: list[core.SwapSuggestion]) -> None:
    if not suggestions:
        return
    table = Table(title="Sensitivitet — fagbytte (nest-beste valgfag)", header_style="bold magenta")
    for col in ["Bytt inn", "Poeng inn", "Bytt ut", "Poeng ut", "Snitt-endring"]:
        table.add_column(col)
    for s in suggestions:
        table.add_row(s.inn, _fmt(s.forventet_poeng_inn), s.ut,
                      _fmt(s.forventet_poeng_ut), _fmt(s.snitt_endring, 4))
    console.print(table)


def print_capacity(margins: list[core.CapacityMargin], increase_n: bool) -> None:
    tittel = ("Sensitivitet — kapasitet (+1 plass OG +1 fag totalt)" if increase_n
              else "Sensitivitet — kapasitet (+1 plass, N fast)")
    table = Table(title=tittel, header_style="bold yellow")
    for col in ["Termin", "Snitt før", "Snitt etter", "Endring"]:
        table.add_column(col)
    for m in margins:
        table.add_row(m.termin, _fmt(m.snitt_baseline), _fmt(m.snitt_ny),
                      _fmt(m.snitt_endring, 4))
    console.print(table)


# --------------------------------------------------------------------------- #
# Hovedflyt
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    years = core.recent_years(args.aar, args.gjeldende_aar)

    # --list-avdelinger: skriv ut institutt/fakultet og avslutt
    if args.list_avdelinger:
        avd = core.fetch_faculties(args.institusjon, str(args.gjeldende_aar - 1), Path(args.cache))
        if not avd:
            console.print("[red]Fant ingen avdelinger for institusjonen.[/red]")
            return 1
        table = Table(title=f"Avdelinger (institutt/fakultet) — institusjon {args.institusjon}",
                      header_style="bold cyan")
        table.add_column("Avdelingskode")
        table.add_column("Navn")
        for kode in sorted(avd):
            table.add_row(kode, avd[kode])
        console.print(table)
        return 0

    if args.n is None or not args.semestre:
        console.print("[red]--n og --semestre er påkrevd (utenom --list-avdelinger).[/red]")
        return 2
    termins = args.semestre
    for t in termins:
        try:
            core.semestertype(t)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            return 2
    capacity = _parse_capacity(args.kapasitet, termins, args.default_kapasitet)

    console.print(f"[dim]Henter karakterdata for institusjon {args.institusjon}, "
                  f"år {', '.join(years)} ...[/dim]")
    try:
        df = core.fetch_grades(args.institusjon, years, Path(args.cache),
                               use_cache=not args.ingen_cache)
    except core.DBHError as e:
        console.print(f"[red]Feil ved datahenting: {e}[/red]")
        return 1
    if df.empty:
        console.print("[red]Ingen data returnert fra DBH. Sjekk institusjonskode og år.[/red]")
        return 1

    # pool
    avd = args.avdeling or None
    if args.pool:
        pool = list(args.pool)
        if avd:
            fac = core.courses_in_faculties(df, avd)
            pool = [c for c in pool if c in fac]
    elif args.prefiks or avd:
        pool = core.suggest_pool(df, args.prefiks, avd)
        kilde = []
        if args.prefiks:
            kilde.append(f"prefiks {args.prefiks}")
        if avd:
            navn = core.fetch_faculties(args.institusjon, str(args.gjeldende_aar - 1),
                                        Path(args.cache))
            kilde.append("avdeling " + ", ".join(f"{a} ({navn.get(a, a)})" for a in avd))
        console.print(f"[dim]Foreslått pool fra {', '.join(kilde)}: {len(pool)} emner.[/dim]")
    else:
        console.print("[red]Oppgi enten --pool, --prefiks eller --avdeling.[/red]")
        return 2

    # fjern obligatoriske fra pool og verifiser koder finnes
    oblig = list(args.obligatoriske)
    pool = [c for c in pool if c not in set(oblig)]
    _, missing_o = core.verify_codes_exist(df, oblig)
    if missing_o:
        console.print(f"[yellow]Advarsel: obligatoriske koder uten data i datasettet: "
                      f"{missing_o} (behandles som tilgjengelige i alle terminer, "
                      f"teller ikke i snittet).[/yellow]")
    found_pool, missing_pool = core.verify_codes_exist(df, pool)
    if missing_pool:
        console.print(f"[yellow]Advarsel: {len(missing_pool)} pool-koder finnes ikke i data "
                      f"og fjernes: {missing_pool[:10]}{' ...' if len(missing_pool) > 10 else ''}[/yellow]")
    pool = found_pool

    # krav-grupper (ERS + generelle)
    groups = _build_requirement_groups(args, df)
    for g in groups:
        console.print(f"[dim]Krav-gruppe '{g.name}': minst {g.min_count} av "
                      f"{len(g.codes)} fag.[/dim]")

    # emnenavn (DBH mangler navn -> valgfri lokal CSV)
    name_paths = [args.emnenavn_fil] if args.emnenavn_fil else None
    name_map = core.load_course_names(name_paths, args.cache)
    if not name_map:
        console.print("[dim]Ingen emnenavn-fil funnet (DBH har ikke emnenavn). "
                      "Legg emnekode;navn i ./emnenavn.csv for å vise navn.[/dim]")

    # ekskluderte fag
    ekskluder = args.ekskluder or []
    if ekskluder:
        console.print(f"[dim]Ekskluderer {ekskluder} — nest beste fag velges i stedet.[/dim]")

    # aggregering
    course_stats = core.compute_course_stats(df)
    sem_stats = core.compute_course_semester_stats(df)
    lut = core.points_lookup(sem_stats)

    # optimaliser
    result = core.optimize(oblig, pool, args.n, termins, capacity, lut,
                           use_ilp=not args.greedy, requirement_groups=groups,
                           ekskluder=ekskluder)
    if not result.feasible:
        console.print(Panel(f"[red]Ingen gyldig løsning:[/red]\n{result.message}",
                            title="Infeasibel", border_style="red"))
        return 1

    print_selected(result, course_stats, sem_stats, name_map)
    print_plan(result)
    print_total(result)

    swaps = core.course_swap_sensitivity(result, pool, lut, termins, top_k=5,
                                         requirement_groups=groups, ekskluder=ekskluder)
    print_swap(swaps)

    margins = core.capacity_sensitivity(oblig, pool, args.n, termins, capacity, lut,
                                        result, increase_n=False, requirement_groups=groups,
                                        ekskluder=ekskluder)
    print_capacity(margins, increase_n=False)
    if args.ok_n:
        margins_n = core.capacity_sensitivity(oblig, pool, args.n, termins, capacity, lut,
                                              result, increase_n=True, requirement_groups=groups,
                                              ekskluder=ekskluder)
        print_capacity(margins_n, increase_n=True)

    if args.eksport:
        path = core.export_plan(result, args.eksport, course_stats, name_map)
        console.print(f"[green]Plan eksportert til {path}[/green]")

    console.print(Panel(core.DISCLAIMER, title="Viktige forbehold", border_style="dim"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
