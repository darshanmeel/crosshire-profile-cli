"""The label of an output comes from the check of the finished file: one planted name is caught, a clean result passes."""
import json
import shutil

import duckdb
import pytest
import sample

from profiler.__main__ import main
from profiler.label import CHECKED, FOUND, OPEN, UNPROVEN, label_of, suspect

fixture, parametrize = pytest.fixture, pytest.mark.parametrize
SECRET = "Anna Birke"                                        # stands in customers.name of the sample


@fixture(scope="module")
def place(tmp_path_factory):
    folder = tmp_path_factory.mktemp("label")
    (folder / "data").mkdir()
    con = duckdb.connect()
    for t, view in sample.tables(con).items():
        con.execute(f"COPY {view} TO '{folder}/data/{t}.parquet'")
    assert con.execute("SELECT count(*) FROM customers WHERE name = ?", [SECRET]).fetchone()[0]
    assert main(["run", f"{folder}/data", "-o", f"{folder}/closed", "--anonymize", "--seed", "3"]) == 0
    assert main(["profile", f"{folder}/data", "-o", f"{folder}/open.json"]) == 0
    return folder


def first_line(folder):
    return (folder / "LABEL.txt").read_text().splitlines()[0]


def test_run_is_profile_and_then_make(place, tmp_path, capsys):
    """The same files with the same seed, clean ones pass, and no open profile is left."""
    assert main(["profile", f"{place}/data", "-o", f"{tmp_path}/p.json", "--anonymize"]) == 0
    assert main(["make", f"{tmp_path}/p.json", "-o", f"{tmp_path}/made", "--seed", "3", "--source", f"{place}/data"]) == 0
    assert capsys.readouterr().out.count(CHECKED + ":") == 2
    assert json.loads((tmp_path / "p.json").read_text()) == json.loads((place / "closed/profile.json").read_text())
    for file in (place / "closed/made").iterdir():
        assert file.read_bytes() == (tmp_path / "made" / file.name).read_bytes(), file.name
    assert first_line(place / "closed/made").startswith(CHECKED + ":")
    assert [json.loads(f.read_text())["anonymized"] for f in place.glob("closed/**/*.json")] == [True]


def test_an_open_profile_is_said_everywhere(place, tmp_path, capsys):
    assert main(["make", f"{place}/open.json", "-o", f"{tmp_path}/made"]) == 0
    assert OPEN + ":" in capsys.readouterr().out and first_line(tmp_path / "made").startswith(OPEN + ":")
    assert json.loads((place / "open.json").read_text())["label"]["state"] == OPEN
    assert main(["agent", f"{place}/open.json", "-o", f"{tmp_path}/agent"]) == 2 and not (tmp_path / "agent").exists()


def test_closed_without_the_tables_is_not_proven(place, tmp_path, capsys):
    closed = f"{tmp_path}/later.json"
    assert main(["profile", f"{place}/open.json", "--anonymize", "-o", closed]) == 0
    assert UNPROVEN + ": checked without the source" in capsys.readouterr().out
    assert main(["agent", closed, "-o", f"{tmp_path}/agent"]) == 2
    assert main(["check", closed]) == 3
    assert main(["check", closed, "--source", f"{place}/data"]) == 0 and main(["agent", closed, "-o", f"{tmp_path}/agent"]) == 0
    assert CHECKED in (tmp_path / "agent/README.md").read_text()


def test_a_planted_name_in_a_profile(place, tmp_path, capsys):
    profile = json.loads((place / "closed/profile.json").read_text())
    profile["tables"]["orders"]["columns"]["status"]["values"][1][0] = SECRET
    assert label_of(profile)["state"] == UNPROVEN            # changed after the check
    (tmp_path / "p.json").write_text(json.dumps(profile))
    for source in (["--source", f"{place}/data"], []):
        assert main(["check", f"{tmp_path}/p.json", *source]) == 3
        out = capsys.readouterr().out
        assert FOUND + ":" in out and "orders.status" in out and SECRET not in out
    assert main(["agent", f"{tmp_path}/p.json", "-o", f"{tmp_path}/agent"]) == 2


@parametrize("what", ["made", "copy"])
def test_a_planted_name_in_the_rows(place, tmp_path, capsys, what):
    folder = tmp_path / what
    if what == "copy":
        assert main(["copy", f"{place}/data", "-o", str(folder), "--profile", f"{place}/open.json"]) == 0
        assert first_line(folder).startswith(CHECKED + ":")
    else:
        shutil.copytree(place / "closed/made", folder)
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t AS SELECT * REPLACE (CASE WHEN row_number() OVER () = 7 THEN '{SECRET}' ELSE name END AS name) FROM '{folder}/customers.parquet'")
    con.execute(f"COPY t TO '{folder}/customers.parquet'")
    capsys.readouterr()
    assert main(["check", str(folder), "--source", f"{place}/data", "--profile", f"{place}/open.json"]) == 3
    out = capsys.readouterr().out
    assert FOUND + ":" in out and "customers.name: 1 " in out and SECRET not in out
    assert first_line(folder).startswith(FOUND + ":")
    assert main(["check", str(folder)]) == 3 and "look like a real person" in capsys.readouterr().out


def test_clean_rows_without_the_source_are_not_proven(place, tmp_path, capsys):
    shutil.copytree(place / "closed/made", tmp_path / "made")
    assert main(["check", f"{tmp_path}/made"]) == 3
    assert UNPROVEN + ": checked without the source" in capsys.readouterr().out


def test_what_looks_real_without_the_source():
    """The bank number is the well-known example of the standard, with 00 as check digits it cannot exist."""
    assert all(map(suspect, ["anna.b@mail.test", "DE89 3704 0044 0532 0130 00", SECRET]))
    assert not any(map(suspect, ["KONDUER.PEGUR360@EXAMPLE.ORG", "DE00227520710678517082", "Konduer Pegur", "ORD-2024-000123"]))


@fixture(scope="module")
def club(tmp_path_factory):
    """Names in a column that does not say so, and measured as text: "Surname, First"."""
    folder = tmp_path_factory.mktemp("club")
    (folder / "data").mkdir()
    con = duckdb.connect()
    con.execute("""CREATE TABLE guests AS SELECT i AS guest_no, last || ', ' || first AS label, ['Aalen', 'Bremen', 'Celle'][1 + (hash(i) % 3)::INTEGER] AS place FROM (SELECT i,
        ['Tvardik', 'Omulec', 'Hrdlauer', 'Quendtfeld', 'Szczygiel'][1 + (hash(i, 1) % 5)::INTEGER] || ['', 'mann', 'ski', 'hofer'][1 + (hash(i, 2) % 4)::INTEGER] AS last,
        ['Ottilie', 'Bogumil', 'Kunigunde', 'Hadubrand', 'Swantje', 'Ekkehart', 'Notker', 'Philomena', 'Gerlinde', 'Isidor'][1 + (hash(i, 3) % 10)::INTEGER] AS first FROM range(900) t(i))""")
    con.execute("""CREATE TABLE calls AS SELECT j AS call_no, guest_no, (hash(j, 5) % 90)::INTEGER AS minutes, CASE WHEN j % 9 = 0 THEN 'asked for by ' || label END AS note
        FROM (SELECT j, (hash(j) % 900)::BIGINT AS guest_no FROM range(5000) t(j)) JOIN guests USING (guest_no)""")
    for t in ("guests", "calls"):
        con.execute(f"COPY {t} TO '{folder}/data/{t}.parquet'")
    assert main(["profile", f"{folder}/data", "-o", f"{folder}/open.json"]) == 0
    assert main(["run", f"{folder}/data", "-o", f"{folder}/closed", "--anonymize"]) == 0
    return folder


@parametrize("table, column, text", [("calls", "note", "please ring Quendtfeldhofer, Ottilie again"), ("guests", "place", "Hrdlauerski"), ("calls", "note", "a word with OMULEC in it")])
def test_a_name_inside_a_text_and_a_single_surname(club, tmp_path, capsys, table, column, text):
    shutil.copytree(club / "closed/made", tmp_path / "made")
    check = ["check", f"{tmp_path}/made", "--source", f"{club}/data", "--profile", f"{club}/open.json"]
    assert main(check) == 0
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t AS SELECT * REPLACE (CASE WHEN row_number() OVER () = 7 THEN '{text}' ELSE {column} END AS {column}) FROM '{tmp_path}/made/{table}.parquet'")
    con.execute(f"COPY t TO '{tmp_path}/made/{table}.parquet'")
    capsys.readouterr()
    assert main(check) == 3
    out = capsys.readouterr().out
    assert FOUND + ":" in out and f"{table}.{column}: 1 " in out and text not in out


def test_rows_of_an_open_profile_stay_not_anonymised(club, tmp_path, capsys):
    assert main(["make", f"{club}/open.json", "-o", f"{tmp_path}/made"]) == 0
    for source in (["--source", f"{club}/data", "--profile", f"{club}/open.json"], []):
        assert main(["check", f"{tmp_path}/made", *source]) == 3
        assert first_line(tmp_path / "made").startswith(OPEN + ":") and "ANONYMISED AND CHECKED:" not in capsys.readouterr().out
