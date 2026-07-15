"""pytest-tester for core.py.

Dekker: forventet-poeng-beregning, per-semester poeng, semestertilgjengelighet,
ILP-kapasitet per termin og riktig antall valgfag, fleksibelt fag i beste semester,
og at kapasitets-marginalanalyse gir ikke-negativ snittendring med N fast.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402


# --------------------------------------------------------------------------- #
# Hjelper: bygg en rå-DataFrame slik DBH-laget produserer den
# --------------------------------------------------------------------------- #
def make_df(rows: list[tuple[str, str, str, str, int]]) -> pd.DataFrame:
    """rows = (emnekode, årstall, semester, karakter, antall)."""
    return pd.DataFrame(
        [{core.COL_INST: "1240", core.COL_EMNE: e, core.COL_AAR: a,
          core.COL_SEM: s, core.COL_KAR: k, "antall": n}
         for (e, a, s, k, n) in rows]
    )


# --------------------------------------------------------------------------- #
# Forventet poeng
# --------------------------------------------------------------------------- #
def test_expected_points_known_distribution():
    # A=2, B=2, C=1  -> (5*2 + 4*2 + 3*1) / 5 = 21/5 = 4.2
    counts = {"A": 2, "B": 2, "C": 1}
    mean, n_ae, std = core._expected_points(counts)
    assert n_ae == 5
    assert mean == pytest.approx(4.2)


def test_expected_points_ignores_fghtx():
    # F/G/H/T/X skal ikke telle
    counts = {"A": 1, "E": 1, "F": 100, "G": 50, "X": 10}
    mean, n_ae, _ = core._expected_points(counts)
    assert n_ae == 2
    assert mean == pytest.approx(3.0)  # (5 + 1) / 2


def test_expected_points_empty():
    mean, n_ae, std = core._expected_points({"F": 10})
    assert n_ae == 0
    assert math.isnan(mean)


def test_course_stats_andeler_and_stderr():
    df = make_df([("ABC100", "2023", "1", "A", 2),
                  ("ABC100", "2023", "1", "B", 2),
                  ("ABC100", "2023", "1", "C", 1)])
    stats = core.compute_course_stats(df)
    row = stats[stats["emnekode"] == "ABC100"].iloc[0]
    assert row["forventet_poeng"] == pytest.approx(4.2)
    assert row["n_AE"] == 5
    assert row["andel_A"] == pytest.approx(2 / 5)
    assert row["andel_AB"] == pytest.approx(4 / 5)
    # standardfeil = std / sqrt(n)
    std = math.sqrt((2 * (5 - 4.2) ** 2 + 2 * (4 - 4.2) ** 2 + 1 * (3 - 4.2) ** 2) / 5)
    assert row["standardfeil"] == pytest.approx(std / math.sqrt(5))
    assert bool(row["lavt_datagrunnlag"]) is True  # n_AE=5 < 20


# --------------------------------------------------------------------------- #
# Per semestertype
# --------------------------------------------------------------------------- #
def test_per_semester_different_vaar_host():
    # Vår: bare A (5.0). Høst: bare C (3.0).
    df = make_df([("FLEX1", "2023", "1", "A", 30),
                  ("FLEX1", "2023", "3", "C", 30)])
    sem = core.compute_course_semester_stats(df)
    row = sem[sem["emnekode"] == "FLEX1"].iloc[0]
    assert row["forventet_poeng_vår"] == pytest.approx(5.0)
    assert row["forventet_poeng_høst"] == pytest.approx(3.0)
    assert row["n_AE_vår"] == 30
    assert row["n_AE_høst"] == 30


def test_low_data_flag_per_semester():
    df = make_df([("X", "2023", "1", "A", 25),    # vår: nok
                  ("X", "2023", "3", "A", 5)])     # høst: tynt
    sem = core.compute_course_semester_stats(df)
    row = sem[sem["emnekode"] == "X"].iloc[0]
    assert not row["lav_vår"]
    assert row["lav_høst"]


# --------------------------------------------------------------------------- #
# Semestertilgjengelighet
# --------------------------------------------------------------------------- #
def test_semester_availability_only_one_type():
    # Emne kun med vårdata -> kun plasserbart vår
    df = make_df([("VONLY", "2023", "1", "A", 30)])
    lut = core.points_lookup(core.compute_course_semester_stats(df))
    assert core.SEMESTER_VAAR in lut["VONLY"]
    assert core.SEMESTER_HOST not in lut["VONLY"]
    valid = core._valid_termins("VONLY", lut, ["2026H", "2027V"], assume_available_if_no_data=False)
    assert valid == ["2027V"]


def test_semestertype_parsing():
    assert core.semestertype("2026H") == core.SEMESTER_HOST
    assert core.semestertype("2027V") == core.SEMESTER_VAAR
    with pytest.raises(ValueError):
        core.semestertype("2027")


# --------------------------------------------------------------------------- #
# Optimalisering
# --------------------------------------------------------------------------- #
def build_lut():
    """Et lite testunivers med kjente poeng."""
    return {
        # obligatoriske
        "OBL1": {core.SEMESTER_VAAR: 3.0, core.SEMESTER_HOST: 4.5},   # fleksibel oblig
        "OBL2": {core.SEMESTER_HOST: 3.0},                            # kun høst
        # valgfag, sortert fallende på beste poeng
        "V_TOP": {core.SEMESTER_VAAR: 4.8, core.SEMESTER_HOST: 4.8},
        "V_MID": {core.SEMESTER_VAAR: 4.0, core.SEMESTER_HOST: 3.0},  # fleksibel
        "V_LOW": {core.SEMESTER_VAAR: 2.0, core.SEMESTER_HOST: 2.0},
        "V_VAAR": {core.SEMESTER_VAAR: 4.6},                          # kun vår
    }


def test_optimization_respects_count_and_capacity():
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 2, "2027V": 2}
    res = core.optimize(["OBL1", "OBL2"], ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                        n_total=4, termins=termins, capacity=cap, lut=lut)
    assert res.feasible
    # 2 obligatoriske + 2 valgfag = 4 fag
    assert len(res.placements) == 4
    assert len(res.valgte_valgfag) == 2
    # kapasitet per termin respektert
    for t in termins:
        n_in_t = sum(1 for p in res.placements if p.termin == t)
        assert n_in_t <= cap[t]
    # de to beste valgfagene velges (V_TOP=4.8, V_VAAR=4.6)
    assert set(res.valgte_valgfag) == {"V_TOP", "V_VAAR"}


def test_flexible_course_lands_in_best_semester():
    # OBL1 er best om høst (4.5 vs 3.0). Med rikelig kapasitet skal den havne høst.
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 5, "2027V": 5}
    res = core.optimize(["OBL1"], ["V_TOP"], n_total=2, termins=termins, capacity=cap, lut=lut)
    assert res.feasible
    obl1 = next(p for p in res.placements if p.emnekode == "OBL1")
    assert obl1.semestertype == core.SEMESTER_HOST
    assert obl1.forventet_poeng == pytest.approx(4.5)


def test_capacity_forces_flexible_to_worse_semester():
    # Kun høst-termin har plass til ett fag; OBL2 (kun høst) tar den, så OBL1 må til vår.
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 1, "2027V": 1}
    res = core.optimize(["OBL1", "OBL2"], [], n_total=2, termins=termins, capacity=cap, lut=lut)
    assert res.feasible
    obl1 = next(p for p in res.placements if p.emnekode == "OBL1")
    obl2 = next(p for p in res.placements if p.emnekode == "OBL2")
    assert obl2.semestertype == core.SEMESTER_HOST     # tvunget
    assert obl1.semestertype == core.SEMESTER_VAAR     # presset til dårligere semester


def test_infeasible_too_little_capacity():
    lut = build_lut()
    res = core.optimize(["OBL1"], ["V_TOP"], n_total=5,
                        termins=["2026H"], capacity={"2026H": 2}, lut=lut)
    assert not res.feasible
    assert "kapasitet" in res.message.lower()


def test_infeasible_mandatory_without_semester():
    lut = {"OBLX": {core.SEMESTER_VAAR: 3.0}}  # kun vår
    # Bare høst-terminer tilgjengelig -> OBLX har ingen gyldig termin
    res = core.optimize(["OBLX"], [], n_total=1, termins=["2026H"], capacity={"2026H": 4},
                        lut=lut, assume_available_if_no_data=False)
    assert not res.feasible
    assert "OBLX" in res.message


def test_requirement_group_forces_member_selected():
    # ERS-gruppen har bare svake fag; uten kravet ville de aldri blitt valgt.
    lut = build_lut()
    lut["ERS_A"] = {core.SEMESTER_VAAR: 2.5, core.SEMESTER_HOST: 2.5}
    lut["ERS_B"] = {core.SEMESTER_VAAR: 3.0, core.SEMESTER_HOST: 3.0}
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    ers = core.RequirementGroup("ERS", ["ERS_A", "ERS_B"], min_count=1)
    res = core.optimize(["OBL1"], ["V_TOP", "V_MID", "ERS_A", "ERS_B"],
                        n_total=3, termins=termins, capacity=cap, lut=lut,
                        requirement_groups=[ers])
    assert res.feasible
    # nøyaktig ett ERS-fag valgt, og det beste (ERS_B = 3.0)
    ers_valgt = [c for c in res.valgte_valgfag if c in ("ERS_A", "ERS_B")]
    assert ers_valgt == ["ERS_B"]
    # faget er tagget med gruppenavnet
    p = next(p for p in res.placements if p.emnekode == "ERS_B")
    assert p.krav_gruppe == "ERS"


def test_requirement_group_satisfied_by_mandatory_member():
    # Hvis et obligatorisk fag er ERS-medlem, er kravet allerede dekket.
    lut = build_lut()
    lut["OBL2_ERS"] = {core.SEMESTER_HOST: 3.0}
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    ers = core.RequirementGroup("ERS", ["OBL2_ERS", "ERS_X"], min_count=1)
    lut["ERS_X"] = {core.SEMESTER_VAAR: 2.0}
    res = core.optimize(["OBL1", "OBL2_ERS"], ["V_TOP", "V_MID", "ERS_X"],
                        n_total=3, termins=termins, capacity=cap, lut=lut,
                        requirement_groups=[ers])
    assert res.feasible
    # ERS_X (svakt) skal IKKE være nødvendig siden OBL2_ERS dekker kravet
    assert "ERS_X" not in res.valgte_valgfag


def test_requirement_group_infeasible_when_no_member_has_data():
    lut = build_lut()
    ers = core.RequirementGroup("ERS", ["GHOST1", "GHOST2"], min_count=1)
    res = core.optimize(["OBL1"], ["V_TOP", "V_MID"], n_total=3,
                        termins=["2026H", "2027V"], capacity={"2026H": 3, "2027V": 3},
                        lut=lut, requirement_groups=[ers],
                        assume_available_if_no_data=False)
    assert not res.feasible
    assert "ERS" in res.message


def test_requirement_group_greedy_also_satisfies():
    lut = build_lut()
    lut["ERS_A"] = {core.SEMESTER_VAAR: 2.5, core.SEMESTER_HOST: 2.5}
    ers = core.RequirementGroup("ERS", ["ERS_A"], min_count=1)
    res = core.optimize(["OBL1"], ["V_TOP", "V_MID", "ERS_A"], n_total=3,
                        termins=["2026H", "2027V"], capacity={"2026H": 3, "2027V": 3},
                        lut=lut, requirement_groups=[ers], use_ilp=False)
    assert res.feasible
    assert "ERS_A" in res.valgte_valgfag


def test_swap_does_not_remove_sole_group_member():
    # ERS-faget er svakest valgt, men er eneste dekning -> skal ikke foreslås byttet ut.
    lut = build_lut()
    lut["ERS_A"] = {core.SEMESTER_VAAR: 2.5, core.SEMESTER_HOST: 2.5}
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    ers = core.RequirementGroup("ERS", ["ERS_A"], min_count=1)
    pool = ["V_TOP", "V_MID", "V_LOW", "V_VAAR", "ERS_A"]
    res = core.optimize(["OBL1"], pool, n_total=3, termins=termins, capacity=cap, lut=lut,
                        requirement_groups=[ers])
    assert "ERS_A" in res.valgte_valgfag
    swaps = core.course_swap_sensitivity(res, pool, lut, termins, top_k=5,
                                         requirement_groups=[ers])
    assert all(s.ut != "ERS_A" for s in swaps)


def test_greedy_matches_ilp_on_simple_case():
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    ilp = core.optimize(["OBL1", "OBL2"], ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                        4, termins, cap, lut, use_ilp=True)
    greedy = core.optimize(["OBL1", "OBL2"], ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                           4, termins, cap, lut, use_ilp=False)
    assert ilp.feasible and greedy.feasible
    assert ilp.snitt == pytest.approx(greedy.snitt)


# --------------------------------------------------------------------------- #
# Sensitivitet
# --------------------------------------------------------------------------- #
def test_capacity_margin_nonnegative_with_fixed_n():
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 2, "2027V": 2}
    base = core.optimize(["OBL1", "OBL2"], ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                         4, termins, cap, lut)
    margins = core.capacity_sensitivity(["OBL1", "OBL2"],
                                        ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                                        4, termins, cap, lut, base, increase_n=False)
    assert margins
    for m in margins:
        if not math.isnan(m.snitt_endring):
            # med N fast kan økt kapasitet aldri gjøre snittet dårligere
            assert m.snitt_endring >= -1e-9


def test_swap_suggestions_point_to_next_best():
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 2, "2027V": 2}
    res = core.optimize(["OBL1", "OBL2"], ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                        4, termins, cap, lut)
    swaps = core.course_swap_sensitivity(res, ["V_TOP", "V_MID", "V_LOW", "V_VAAR"],
                                         lut, termins, top_k=5)
    # V_MID og V_LOW kom ikke med; de skal dukke opp som bytte-kandidater
    inn = {s.inn for s in swaps}
    assert "V_MID" in inn
    # bytter inn et svakere fag -> ikke-positiv endring
    for s in swaps:
        assert s.snitt_endring <= 1e-9


# --------------------------------------------------------------------------- #
# Pool / verifisering
# --------------------------------------------------------------------------- #
def test_suggest_pool_by_prefix_and_base_code():
    df = make_df([("FIE400-1", "2023", "1", "A", 5),
                  ("FIE402", "2023", "1", "B", 5),
                  ("BUS444", "2023", "1", "C", 5),
                  ("ECO401", "2023", "1", "A", 5)])
    pool = core.suggest_pool(df, ["FIE", "BUS"])
    assert pool == ["BUS444", "FIE400", "FIE402"]
    assert "ECO401" not in pool


def test_verify_codes_exist():
    df = make_df([("FIE400-1", "2023", "1", "A", 5)])
    found, missing = core.verify_codes_exist(df, ["FIE400", "FANT404"])
    assert found == ["FIE400"]
    assert missing == ["FANT404"]


def make_df_avd(rows):
    """rows = (emnekode, avdkode, avdnavn, semester, karakter, antall)."""
    return pd.DataFrame(
        [{core.COL_INST: "1240", core.COL_AVD: avd, core.COL_AVDNAVN: navn,
          core.COL_EMNE: e, core.COL_AAR: "2024", core.COL_SEM: s,
          core.COL_KAR: k, "antall": n}
         for (e, avd, navn, s, k, n) in rows]
    )


def test_course_faculty_map_dominant_owner():
    # FIE400 har flest kandidater under Institutt for finans
    df = make_df_avd([
        ("FIE400-1", "145000", "Institutt for finans", "1", "A", 100),
        ("FIE400-1", "160000", "Institutt for foretaksøkonomi", "1", "A", 5),
        ("BUS446", "160000", "Institutt for foretaksøkonomi", "1", "B", 50),
    ])
    fmap = core.course_faculty_map(df)
    assert fmap["FIE400"]["kode"] == "145000"
    assert fmap["FIE400"]["navn"] == "Institutt for finans"
    assert fmap["BUS446"]["kode"] == "160000"


def test_courses_in_faculties_and_pool_filter():
    df = make_df_avd([
        ("FIE400-1", "145000", "Institutt for finans", "1", "A", 100),
        ("BUS446", "160000", "Institutt for foretaksøkonomi", "1", "B", 50),
        ("ECN421", "140000", "Institutt for samfunnsøkonomi", "1", "C", 30),
    ])
    finans = core.courses_in_faculties(df, ["145000"])
    assert finans == {"FIE400"}
    # pool avgrenset til finans + samfunnsøkonomi
    pool = core.suggest_pool(df, prefixes=None, avdkoder=["145000", "140000"])
    assert pool == ["ECN421", "FIE400"]
    # kombinert med prefiks: bare FIE i finans
    pool2 = core.suggest_pool(df, prefixes=["FIE"], avdkoder=["145000"])
    assert pool2 == ["FIE400"]


def test_exclusion_picks_next_best():
    lut = build_lut()
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    pool = ["V_TOP", "V_MID", "V_LOW", "V_VAAR"]
    base = core.optimize(["OBL1"], pool, n_total=3, termins=termins, capacity=cap, lut=lut)
    assert "V_TOP" in base.valgte_valgfag   # V_TOP (4.8) er best
    # ekskluder V_TOP -> skal velge nest beste (V_VAAR 4.6) i stedet
    res = core.optimize(["OBL1"], pool, n_total=3, termins=termins, capacity=cap, lut=lut,
                        ekskluder=["V_TOP"])
    assert res.feasible
    assert "V_TOP" not in res.valgte_valgfag
    assert "V_VAAR" in res.valgte_valgfag
    assert res.snitt <= base.snitt          # å fjerne det beste kan ikke løfte snittet


def test_exclusion_of_group_member_forces_other_ers():
    lut = build_lut()
    lut["ERS_A"] = {core.SEMESTER_VAAR: 4.0}
    lut["ERS_B"] = {core.SEMESTER_VAAR: 3.0}
    ers = core.RequirementGroup("ERS", ["ERS_A", "ERS_B"], min_count=1)
    termins = ["2026H", "2027V"]
    cap = {"2026H": 3, "2027V": 3}
    res = core.optimize(["OBL1"], ["V_TOP", "ERS_A", "ERS_B"], n_total=3, termins=termins,
                        capacity=cap, lut=lut, requirement_groups=[ers], ekskluder=["ERS_A"])
    assert res.feasible
    assert "ERS_A" not in res.valgte_valgfag
    assert "ERS_B" in res.valgte_valgfag    # kravet dekkes av det gjenværende medlemmet


def test_load_course_names(tmp_path):
    p = tmp_path / "emnenavn.csv"
    p.write_text("emnekode;navn\nFIE402-1;Corporate Finance\nBUS446;Sustainable Business Models\n",
                 encoding="utf-8")
    names = core.load_course_names([p])
    assert names["FIE402"] == "Corporate Finance"       # versjonssuffiks strippet
    assert names["BUS446"] == "Sustainable Business Models"


def test_load_course_names_missing_returns_empty(tmp_path):
    assert core.load_course_names([tmp_path / "finnesikke.csv"], cache_dir=tmp_path) == {}


def test_points_to_letter():
    assert core.points_to_letter(4.6) == "A"
    assert core.points_to_letter(4.2) == "B"
    assert core.points_to_letter(3.0) == "C"
    assert core.points_to_letter(1.4) == "E"
