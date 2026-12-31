"""The commands as a person or an agent types them, the pages and the folder for an agent."""
import json
import re
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
import sample

from profiler.__main__ import main
from profiler.agent import write_agent_folder
from profiler.label import CHECKED, digest, make_label
from profiler.pages import profile_page

parametrize, fixture = pytest.mark.parametrize, pytest.fixture


@fixture(scope="module")
def place(tmp_path_factory):
    """The shop as files, with an open and a closed profile."""
    folder = tmp_path_factory.mktemp("shop")
    (folder / "data").mkdir()
    con = duckdb.connect()
    for t, view in sample.tables(con).items():
        con.execute(f"COPY {view} TO '{folder}/data/{t}.parquet'")
    (folder / "open.json").write_text(json.dumps(sample.open_profile()))
    (folder / "closed.json").write_text(json.dumps(checked(sample.closed_profile())))
    return folder


def checked(profile):
    """The sample carries the label of a check that passed. That the check is right is the matter of test_label.py."""
    profile["label"] = make_label(CHECKED, "profile") | {"digest": digest(profile)}
    return profile


@fixture(autouse=True)
def own_temp(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))


def run(capsys, *args):
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_ask_and_help(place, capsys):
    code, out, err = run(capsys, "ask", place / "closed.json", "rules", "orders")
    assert code == 0 and "amount = goods + shipping - discount" in out and not err
    for words in (["--json", "rules", "orders"], ["rules", "orders", "--json"]):
        answer = json.loads(run(capsys, "ask", place / "closed.json", *words)[1])
        assert answer["data"][0]["sql"].startswith("SELECT")
    for command in ("profile", "show", "make", "run", "check", "copy", "anonymize", "agent", "ask"):
        with pytest.raises(SystemExit) as e:
            main([command, "--help"])
        assert e.value.code == 0 and len(capsys.readouterr().out.split("\n")) < 52


def test_errors_are_one_plain_sentence(place, capsys):
    (place / "broken.json").write_text("{")
    trimmed = sample.closed_profile()
    del trimmed["tables"]["orders"]                          # taken out by hand before the file is given away
    (place / "trimmed.json").write_text(json.dumps(trimmed))
    (place / "bad.csv").write_text('a,b\n1,"Anna Amsel\n2')
    for args in (["ask", place / "closed.json", "columns", "ordrs"], ["ask", place / "missing.json", "tables"], ["ask", place / "broken.json", "tables"], ["ask", place / "trimmed.json", "tables"], ["show", place / "data", "-o", place / "x.html"],
                 ["run", place / "data", "-o", place], ["copy", place / "open.json", "-o", place / "out"], ["make", place / "closed.json", "-o", place / "out", "--rows", "many"], ["make", place / "closed.json", "-o", place / "out", "--rows", "nothing=5"],
                 ["agent", place / "open.json", "-o", place / "for"], ["profile", place / "open.json", "-o", place / "p.json"], ["check", place / "data", "--made", place / "none"],
                 ["check", place / "data", "--made", place / "bad.csv"], ["profile", "snowflake:x/y", "-o", place / "p.json"]):
        code, out, err = run(capsys, *args)
        assert code == (1 if {place / "missing.json", place / "none", place / "bad.csv"} & set(args) else 2) and err.startswith("Error: ") and err.count("\n") == 1 and not out, args
        assert "Traceback" not in err and "Anna" not in err and "Unexpected" not in err, err


def test_unknown_faults_do_not_quote_a_value(place, capsys, monkeypatch):
    def broken(*args):
        raise ValueError("could not convert 'Anna Amsel'")
    monkeypatch.setattr("profiler.pages.profile_page", broken)
    code, _, err = run(capsys, "show", place / "closed.json", "-o", place / "x.html")
    assert code == 1 and "Anna" not in err and "ValueError in __main__.py" in err


def test_check_as_a_command(place, capsys):
    page = place / "check.html"
    code, out, _ = run(capsys, "check", place / "data", "--made", place / "data", "--profile", place / "open.json", "-o", page)
    assert code == 3 and "NOT SAFE" in out and "found again" in out
    text = page.read_text()
    assert "Not passed" in text and "FOUND AGAIN" in text
    code, out, _ = run(capsys, "check", place / "data", "--made", place / "data", "--profile", place / "open.json", "--json")
    assert code == 3 and json.loads(out)["passed"] is False


def test_pages_stay_offline_and_escape(place):
    evil = '<script>alert("x")</script>'
    profile = json.loads(json.dumps(sample.closed_profile()).replace('"returns"', json.dumps(evil)))
    columns = profile["tables"]["orders"]["columns"]
    columns["country"]["values"][0][0] = evil
    profile["left_out"].append(evil)
    text = profile_page(profile)
    assert "<script" not in text and "&lt;script&gt;" in text
    assert not re.search(r'(src|href)="(?!#)', text) and "http" not in text.replace("http-equiv", "")
    closed, open_ = profile_page(sample.closed_profile()), profile_page(sample.open_profile())
    assert "REAL VALUES INSIDE" in open_ and "REAL VALUES INSIDE" not in closed and "not formal differential privacy" in closed
    for part in ("amount = goods + shipping - discount", "orders.customer_id points to customers.id", "valid until", "stroke-dasharray", "Left out"):
        assert part in closed, part


def test_made_rows_through_the_commands(place, capsys):
    """Rows, SQL, files and check together, from a closed profile."""
    assert run(capsys, "ask", place / "closed.json", "rows", "orders", "3")[1].startswith("3 made rows of orders")
    code, out, _ = run(capsys, "ask", place / "closed.json", "sql", "SELECT count(*) AS n FROM orders WHERE channel = 'channel_1' AND discount <> 0", "--json")
    assert code == 0 and json.loads(out)["data"] == [["n"], [0]]
    code, out, _ = run(capsys, "make", place / "closed.json", "-o", place / "made", "--rows", "orders=500")
    assert code == 0 and "orders 500" in out and (place / "made" / "orders.parquet").exists()
    code, out, _ = run(capsys, "agent", place / "closed.json", "-o", place / "with_rows", "--rows", "300")
    assert code == 0 and (place / "with_rows" / "rows" / "orders.parquet").exists()


def test_folder_for_an_agent(place):
    profile = checked(sample.closed_profile())
    out = write_agent_folder(profile, place / "agent")
    assert sorted(p.name for p in out.iterdir()) == ["README.md", "profile.json", "schema.sql"]
    con = duckdb.connect()
    con.execute((out / "schema.sql").read_text())                 # it is real SQL
    assert {t for t, in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()} == set(profile["tables"])
    readme = (out / "README.md").read_text()
    example = re.search(r"```sql\n(.*?)```", readme, re.S)[1]
    sample_con = duckdb.connect()
    sample.tables(sample_con)
    assert sample_con.execute(example).fetchone()[0] == 1         # the example runs on the real tables
    assert "{" not in readme and "ask profile.json tables" in readme


def test_module_runs_without_a_traceback(place):
    done = subprocess.run([sys.executable, "-m", "profiler", "ask", str(place / "closed.json"), "tables"], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert done.returncode == 0 and done.stdout.startswith("Profile of 5 tables, ANONYMISED AND CHECKED") and not done.stderr


def test_a_file_without_names_and_columns_nobody_can_read(tmp_path, capsys):
    """--no-header, INTERVAL in made rows, and the columns that hold only nulls and empty JSON are said."""
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "t.csv").write_text("".join(f"{i},{['red', 'blue'][i % 2]},{i * 7 % 90}.5\n" for i in range(400)))
    code, _, err = run(capsys, "profile", tmp_path / "plain", "-o", tmp_path / "p.json", "--no-header")
    assert code == 0 and len(json.loads((tmp_path / "p.json").read_text())["tables"]["t"]["columns"]) == 3, err
    (tmp_path / "data").mkdir()
    duckdb.connect().execute(f"COPY (SELECT i AS id, to_days((i % 9)::INTEGER) AS wait, {{'a': i}} AS more FROM range(400) t(i)) TO '{tmp_path}/data/t.parquet'")
    assert run(capsys, "profile", tmp_path / "data", "-o", tmp_path / "c.json", "--anonymize")[0] == 0
    code, out, err = run(capsys, "ask", tmp_path / "c.json", "rows", "t", "5")
    assert code == 0 and "5 made rows of t" in out and "Nothing is known about what is in these columns" in out and "t.more" in out, err
    assert "Nothing is known" in run(capsys, "make", tmp_path / "c.json", "-o", tmp_path / "made")[1]
    assert "Nothing is known" in run(capsys, "agent", tmp_path / "c.json", "-o", tmp_path / "agent", "--rows", "50")[1] and "t.more" in (tmp_path / "agent" / "README.md").read_text()


def test_a_column_may_have_the_name_of_an_inner_one(tmp_path):
    """Profile counts the rows per parent as n: a real column n must not get in the way."""
    (tmp_path / "in").mkdir()
    duckdb.sql(f"COPY (SELECT 'r' || i AS run_id, i % 7 AS n, 'job' || i % 5 AS k FROM range(200) t(i)) TO '{tmp_path}/in/a.parquet'")
    duckdb.sql(f"COPY (SELECT 'r' || i % 150 AS run_id, i % 4 AS n, i % 3 AS k FROM range(300) t(i)) TO '{tmp_path}/in/b.parquet'")
    for args in (["profile", tmp_path / "in", "-o", tmp_path / "p.json"], ["copy", tmp_path / "in", "-o", tmp_path / "out", "--profile", tmp_path / "p.json"]):
        done = subprocess.run([sys.executable, "-m", "profiler", *map(str, args)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr


def test_an_error_built_on_ours_is_ours_and_any_other_is_not():
    from profiler.__main__ import own
    from profiler.sources import SourceError
    outside = type("OfTheUI", (SourceError,), {"__module__": "profile_ui.server"})
    assert own(outside("a safe text")) and own(SourceError("x")) and not own(ValueError("may quote a row"))
