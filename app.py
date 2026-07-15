"""app.py — Streamlit-frontend for karaktersnitt-optimalisereren.

Kjør:  streamlit run app.py
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st

import core

st.set_page_config(page_title="Karaktersnitt-optimalisering", layout="wide")
st.title("🎓 Optimaliser valgfag og semesterplassering for karaktersnitt")
st.caption("Basert på DBH tabell 308 «Karakterer (aggregert)». NHH = institusjonskode 1240.")


# --------------------------------------------------------------------------- #
# Sidebar — input
# --------------------------------------------------------------------------- #
@st.cache_data(show_spinner="Henter institusjonsliste …")
def load_institutions(year: str) -> dict[str, str]:
    return core.fetch_institutions(year, Path("./cache"))


@st.cache_data(show_spinner="Henter avdelinger …")
def load_faculties(inst: str, year: str) -> dict[str, str]:
    return core.fetch_faculties(inst, year, Path("./cache"))


with st.sidebar:
    st.header("Innstillinger")
    gjeldende_aar = st.number_input("Gjeldende år (siste komplette = dette − 1)",
                                    min_value=2010, max_value=2100, value=2026)
    aar = st.number_input("Antall historiske år", min_value=1, max_value=10, value=3)

    inst_map = load_institutions(str(int(gjeldende_aar) - 1))
    if inst_map:
        koder = sorted(inst_map)
        def _label(k: str) -> str:
            return f"{k} — {inst_map.get(k, k)}"
        default_idx = koder.index(core.DEFAULT_INSTITUSJON) if core.DEFAULT_INSTITUSJON in koder else 0
        institusjon = st.selectbox("Institusjon", koder, index=default_idx,
                                   format_func=_label)
    else:
        st.warning("Kunne ikke hente institusjonsliste — skriv inn kode manuelt.")
        institusjon = st.text_input("Institusjonskode", value=core.DEFAULT_INSTITUSJON)
    oblig_text = st.text_input("Obligatoriske emnekoder (mellomrom/komma)",
                               value="FIE400E FIE402 FIE441")
    n_total = st.number_input("Totalt antall fag (N)", min_value=1, max_value=40, value=8)

    st.subheader("Valgfag-pool")
    # Fakultet/institutt-filter (DBH Avdelingskode)
    fac_map = load_faculties(institusjon, str(int(gjeldende_aar) - 1))
    valgte_avd: list[str] = []
    if fac_map:
        avd_koder = sorted(fac_map, key=lambda k: fac_map[k])
        valgte_avd = st.multiselect(
            "Fakultet / institutt (valgfritt filter)", avd_koder,
            format_func=lambda k: fac_map.get(k, k))
    prefiks_text = st.text_input("Prefikser (hvis ingen eksplisitt pool)", value="FIE BUS")
    pool_text = st.text_area("Eksplisitt pool (valgfritt)", value="")

    st.subheader("ERS-krav (minst N fra gruppe)")
    ers_text = st.text_area(
        "ERS-fag (NHH-krav)",
        value="ACC413 BUS446 BUS465 ECN421 ENE423 ETI450 ETI452 FIE459")
    ers_min = st.number_input("Minst antall ERS-fag", min_value=0, max_value=5, value=1)

    st.subheader("Semestre og kapasitet")
    semestre_text = st.text_input("Terminer (ordnet)", value="2026H 2027V 2027H")
    default_cap = st.number_input("Default kapasitet per termin", min_value=1, max_value=20, value=4)

    use_ilp = st.checkbox("Bruk ILP (anbefalt)", value=True)
    increase_n = st.checkbox("Marginalanalyse: øk også N med 1", value=False)


def _split(text: str) -> list[str]:
    return [t.strip() for t in text.replace(",", " ").split() if t.strip()]


semestre = _split(semestre_text)
# Per-termin kapasitet-justering
st.sidebar.subheader("Juster kapasitet per termin")
capacity: dict[str, int] = {}
valid_sem = True
for t in semestre:
    try:
        core.semestertype(t)
    except ValueError:
        st.sidebar.error(f"Ugyldig termin: {t}")
        valid_sem = False
        continue
    capacity[t] = st.sidebar.number_input(f"Kapasitet {t}", min_value=0, max_value=20,
                                          value=int(default_cap), key=f"cap_{t}")

run = st.sidebar.button("🚀 Optimaliser", type="primary", disabled=not valid_sem)


# --------------------------------------------------------------------------- #
# Datahenting (cachet i Streamlit i tillegg til parquet)
# --------------------------------------------------------------------------- #
@st.cache_data(show_spinner="Henter karakterdata fra DBH …")
def load_data(inst: str, years: tuple[str, ...]) -> pd.DataFrame:
    return core.fetch_grades(inst, list(years), Path("./cache"))


# --------------------------------------------------------------------------- #
# Kjøring
# --------------------------------------------------------------------------- #
@st.cache_data(show_spinner=False)
def load_names() -> dict[str, str]:
    return core.load_course_names(cache_dir="./cache")


# Låst «kjørt»-tilstand: når man har trykket Optimaliser én gang, kjører resten
# ved hver rerun (så f.eks. ekskluder-menyen re-optimaliserer uten nytt klikk).
if run:
    st.session_state["har_kjort"] = True

if st.session_state.get("har_kjort"):
    years = tuple(core.recent_years(int(aar), int(gjeldende_aar)))
    try:
        df = load_data(institusjon, years)
    except core.DBHError as e:
        st.error(f"Feil ved datahenting: {e}")
        st.stop()
    if df.empty:
        st.error("Ingen data returnert fra DBH. Sjekk institusjonskode og år.")
        st.stop()

    name_map = load_names()
    oblig = _split(oblig_text)
    avd = valgte_avd or None
    if pool_text.strip():
        pool = _split(pool_text)
        if avd:
            fac = core.courses_in_faculties(df, avd)
            pool = [c for c in pool if c in fac]
    else:
        pool = core.suggest_pool(df, _split(prefiks_text), avd)
    pool = [c for c in pool if c not in set(oblig)]

    found_pool, missing_pool = core.verify_codes_exist(df, pool)
    _, missing_o = core.verify_codes_exist(df, oblig)
    pool = found_pool

    # ERS krav-gruppe
    groups: list[core.RequirementGroup] = []
    ers_codes = _split(ers_text)
    if ers_codes and ers_min > 0:
        ers_found, ers_missing = core.verify_codes_exist(df, ers_codes)
        if ers_missing:
            st.warning(f"ERS-koder uten data fjernes: {ers_missing}")
        if ers_found:
            groups.append(core.RequirementGroup("ERS", ers_found, int(ers_min)))

    inst_navn = inst_map.get(institusjon, "") if inst_map else ""
    st.info(f"Institusjon: {institusjon}{' — ' + inst_navn if inst_navn else ''} · "
            f"år: {', '.join(years)} · pool: {len(pool)} emner · "
            f"obligatoriske: {len(oblig)}")
    if missing_o:
        st.warning(f"Obligatoriske koder uten data (antas tilgjengelige overalt, "
                   f"teller ikke i snittet): {missing_o}")
    if missing_pool:
        st.warning(f"{len(missing_pool)} pool-koder finnes ikke i data og er fjernet.")
    if not name_map:
        st.caption("Tips: DBH har ikke emnenavn. Legg en fil `emnenavn.csv` "
                   "(kolonner: emnekode;navn) i prosjektmappen for å vise fagnavn.")

    # Ekskluder fag -> optimaliseringen finner automatisk nest beste
    def _lbl(c: str) -> str:
        return f"{c} — {name_map[c]}" if c in name_map else c
    ekskluder = st.multiselect(
        "Ekskluder fag (fjernes fra vurderingen — nest beste velges automatisk)",
        options=sorted(pool), format_func=_lbl, key="ekskluder")

    course_stats = core.compute_course_stats(df)
    sem_stats = core.compute_course_semester_stats(df)
    lut = core.points_lookup(sem_stats)

    if groups:
        g = groups[0]
        st.info(f"Krav-gruppe '{g.name}': minst {g.min_count} av {len(g.codes)} fag.")

    result = core.optimize(oblig, pool, int(n_total), semestre, capacity, lut,
                           use_ilp=use_ilp, requirement_groups=groups, ekskluder=ekskluder)
    if not result.feasible:
        st.error(f"Ingen gyldig løsning: {result.message}")
        st.stop()

    snitt = result.snitt
    c1, c2, c3 = st.columns(3)
    c1.metric("Forventet totalsnitt", f"{snitt:.3f}")
    c2.metric("≈ Bokstavkarakter", core.points_to_letter(snitt))
    c3.metric("Antall fag med data", result.n_courses_scored)

    st.subheader("Valgte valgfag")
    sel = course_stats[course_stats["emnekode"].isin(result.valgte_valgfag)].merge(
        sem_stats, on="emnekode", how="left")
    sel.insert(1, "emnenavn", sel["emnekode"].map(lambda c: name_map.get(c, "")))
    st.dataframe(sel, use_container_width=True, hide_index=True)

    st.subheader("Semesterplan")
    st.dataframe(core.semester_summary(result), use_container_width=True, hide_index=True)

    with st.expander("Detaljert plan (rad per fag)"):
        st.dataframe(core.plan_dataframe(result, course_stats, name_map),
                     use_container_width=True, hide_index=True)

    st.subheader("Sensitivitet — fagbytte (nest-beste valgfag)")
    swaps = core.course_swap_sensitivity(result, pool, lut, semestre, top_k=5,
                                         requirement_groups=groups, ekskluder=ekskluder)
    if swaps:
        st.dataframe(pd.DataFrame([s.__dict__ for s in swaps]),
                     use_container_width=True, hide_index=True)
    else:
        st.write("Ingen alternative valgfag å bytte inn.")

    st.subheader("Sensitivitet — kapasitet (marginalanalyse)")
    margins = core.capacity_sensitivity(oblig, pool, int(n_total), semestre, capacity, lut,
                                        result, increase_n=False, requirement_groups=groups,
                                        ekskluder=ekskluder)
    st.caption("N fast: +1 plass flytter bare fag mellom terminer (kan løfte snitt ved å "
               "flytte et fleksibelt fag til sitt bedre semester). Aldri negativ.")
    st.dataframe(pd.DataFrame([m.__dict__ for m in margins]),
                 use_container_width=True, hide_index=True)
    if increase_n:
        st.caption("N økt med 1: du tar ETT fag til i den terminen (snitt kan gå ned).")
        margins_n = core.capacity_sensitivity(oblig, pool, int(n_total), semestre, capacity,
                                              lut, result, increase_n=True,
                                              requirement_groups=groups, ekskluder=ekskluder)
        st.dataframe(pd.DataFrame([m.__dict__ for m in margins_n]),
                     use_container_width=True, hide_index=True)

    # Eksport
    plan_df = core.plan_dataframe(result, course_stats, name_map)
    st.download_button("⬇ Last ned plan (CSV)",
                       data=plan_df.to_csv(index=False).encode("utf-8-sig"),
                       file_name="karakterplan.csv", mime="text/csv")

    st.divider()
    st.caption(core.DISCLAIMER)
else:
    st.info("Fyll inn innstillinger i sidefeltet og trykk **Optimaliser**.")
    st.caption(core.DISCLAIMER)
