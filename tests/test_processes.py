"""The command line as another program calls it: one JSON object on stdout, plain exit codes, no questions."""
import json
import subprocess
import sys

import duckdb
import pytest

from profiler.label import CHECKED

fixture = pytest.fixture
HOME = __file__.rsplit("/tests/", 1)[0]


def call(*args):
    done = subprocess.run([sys.executable, "-m", "profiler", *map(str, args)], cwd=HOME, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
    lines = done.stdout.splitlines()
    assert "--json" not in args or len(lines) == 1, done.stdout
    return done.returncode, json.loads(lines[0]) if "--json" in args else done.stdout, done.stderr


@fixture(scope="module")
def place(tmp_path_factory):
    folder = tmp_path_factory.mktemp("processes")
    (folder / "data").mkdir()
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT i AS guest_no, ['Tilda', 'Bero', 'Runa', 'Ivo'][1 + (hash(i) % 4)::INT] || ' ' || ['Krassnig', 'Ulmbach', 'Zehetner'][1 + (hash(i, 1) % 3)::INT] || 'x' || i AS full_name,
        ['north', 'south'][1 + (hash(i, 2) % 2)::INT] AS area, (hash(i, 3) % 900)::INT AS points FROM range(600) t(i)) TO '{folder}/data/guests.parquet'""")
    return folder


def test_a_whole_way_for_a_program(place):
    code, said, err = call("run", place / "data", "-o", place / "r", "--anonymize", "--json")
    assert code == 0 and said["ok"] and said["contract"] == 1 and said["command"] == "run" and said["anonymised"] and said["may_be_shared"] and said["label"]["state"] == CHECKED
    assert said["made"] == {"guests": 600} and said["output"] == str(place / "r") and "measuring guests" in err and CHECKED in err
    code, said, _ = call("ask", place / "r/profile.json", "--json", "columns", "guests")
    assert code == 0 and said["ok"] and said["data"]
    code, said, _ = call("make", place / "r/profile.json", "-o", place / "more", "--json")
    assert code == 0 and said["anonymised"] and not said["checked"] and not said["may_be_shared"]              # not compared yet
    code, said, _ = call("check", place / "more", "--source", place / "data", "--json")
    assert code == 0 and said["may_be_shared"]
    code, said, _ = call("show", place / "r/profile.json", "-o", place / "x.html", "--json")
    assert code == 0 and said["may_be_shared"]
    code, said, _ = call("agent", place / "r/profile.json", "-o", place / "for", "--json")
    assert code == 0 and said["output"].endswith("for")
    code, said, _ = call("copy", place / "data", "-o", place / "copy", "--json")
    assert code == 0 and said["checked"] and not said["may_be_shared"] and said["notes"]          # its rows still belong to persons


def test_real_values_must_be_asked_for(place):
    for args in (["profile", place / "data", "-o", place / "open.json"], ["run", place / "data", "-o", place / "open"]):
        code, said, _ = call(*args, "--json")
        assert code == 2 and not said["ok"] and "--real" in said["error"]
    code, said, err = call("profile", place / "data", "-o", place / "open.json", "--json", "--real")
    assert code == 0 and said["anonymised"] is said["may_be_shared"] is False
    assert not [w for w in ("Krassnig", "Ulmbach", "Zehetner") if w in json.dumps(said) + err]
    code, said, err = call("ask", place / "open.json", "--json", "column guests.full_name")
    assert code == 2 and "--real" in said["error"]
    code, said, _ = call("make", place / "open.json", "-o", place / "m", "--json")
    assert code == 2 and not (place / "m").exists()
    code, said, _ = call("check", place / "open.json", "--source", place / "data", "--json")
    assert code == 3 and not said["ok"] and not said["may_be_shared"]


def test_wrong_calls_and_dry_runs(place):
    for args in (["profile"], ["nonsense"], ["profile", place / "data", "-o", "x.json", "--anonymise"]):
        code, said, err = call(*args, "--json")
        assert code == said["exit_code"] == 2 and said["error"] and not said["ok"] and err
    assert call("profile", place / "none", "-o", "x.json", "--anonymize")[0] == 1          # could not be read
    code, said, _ = call("run", place / "data", "-o", place / "dry", "--anonymize", "--dry-run", "--json")
    assert code == 0 and said["dry_run"] and said["would_read"][0]["table"] == "guests" and said["would_read"][0]["bytes"] > 0 and not (place / "dry").exists()
    code, out, _ = call("copy", place / "data", "-o", place / "dry", "--dry-run")
    assert code == 0 and "would read guests" in out and not (place / "dry").exists()


def test_promises_to_programs(tmp_path, capsys):
    """A dry run writes nothing, rows nobody checked are never clean, and warnings stand in the JSON too."""
    import duckdb
    from profiler.__main__ import main

    def call(*args):
        code = main([*map(str, args), "--json"])
        return code, json.loads(capsys.readouterr().out)
    duckdb.sql("SELECT i AS id, CASE WHEN i % 10 = 0 THEN 'nan'::DOUBLE ELSE i / 7 END AS heat FROM range(600) t(i)").write_parquet(str(tmp_path / "heat.parquet"))
    assert call("profile", tmp_path / "heat.parquet", "-o", tmp_path / "open.json", "--real")[0] == 0
    code, said = call("profile", tmp_path / "open.json", "--anonymize", "--dry-run", "-o", tmp_path / "z.json")
    assert code == 0 and said["dry_run"] and not (tmp_path / "z.json").exists()
    assert call("profile", tmp_path / "heat.parquet", "-o", tmp_path / "p.json", "--anonymize")[1]["may_be_shared"]
    code, said = call("agent", tmp_path / "p.json", "-o", tmp_path / "ag", "--rows", "50")
    assert code == 0 and not said["may_be_shared"] and said["rows_state"] == "NOT PROVEN"
    assert call("agent", tmp_path / "p.json", "-o", tmp_path / "ag2")[1]["may_be_shared"]
    code, said = call("run", tmp_path / "heat.parquet", "-o", tmp_path / "r", "--anonymize", "--rows", "abc")
    assert code == 2 and not said.get("may_be_shared") and not (tmp_path / "r").exists()
    code, said = call("ask", tmp_path / "p.json", "sql", "SELECT avg(heat) AS a, 1.0 / 0 AS b, count(*) AS c FROM heat")
    assert code == 0 and "nan" in str(said["lines"]) and "NaN" not in json.dumps(said)
    assert call("tables", tmp_path / "heat.parquet")[1]["tables"][0]["rows"] is None
    (tmp_path / "title.csv").write_text("Report of the shop\n\nid,level\n" + "".join(f"{i},{i % 9}\n" for i in range(90)))
    assert "left out" in call("profile", tmp_path / "title.csv", "-o", tmp_path / "t.json", "--anonymize")[1]["warnings"][0]


def test_the_version_is_the_one_of_the_package():
    from profiler import __version__
    assert call("--version")[:2] == (0, f"crosshire-profile {__version__}\n")
