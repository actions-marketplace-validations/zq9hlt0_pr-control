import json
import subprocess
import textwrap

from prcontrol.changes import classify_tests
from prcontrol.cli import main


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files, message="c"):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


OLD = """\
    import pytest

    def test_same():
        assert 1

    def test_docs_only():
        \"\"\"old words\"\"\"
        assert 1

    def test_body():
        assert 1

    @pytest.mark.parametrize("x", [1])
    def test_params(x):
        assert x

    class TestC:
        def test_m(self):
            assert 1

    @pytest.mark.parametrize("y", [1])
    class TestMarked:
        def test_y(self, y):
            assert y
    """


def test_classification(tmp_path):
    git(tmp_path, "init", "-q")
    base = commit(tmp_path, {"test_a.py": OLD})
    new = (OLD.replace('old words', 'new words')
           .replace("def test_body():\n        assert 1", "def test_body():\n        assert 2 > 1")
           .replace('"x", [1]', '"x", [1, 2]')
           .replace('"y", [1]', '"y", [2]'))
    new = "    # a new comment shifts every line\n" + new + """
    def test_new():
        assert 1

    class TestInherits(TestC):
        pass

    class TestImported(Elsewhere):
        pass
    """
    head = commit(tmp_path, {"test_a.py": new})
    ids = ["test_a.py::" + name for name in (
        "test_same", "test_docs_only", "test_body", "test_params[1]", "test_params[2]",
        "TestC::test_m", "TestMarked::test_y[2]", "test_new", "TestInherits::test_m",
        "TestImported::test_m")]
    assert list(classify_tests(tmp_path, base, head, ids).values()) == [
        "unchanged", "unchanged", "edited", "edited", "edited",
        "unchanged", "edited", "added", "added", "unknown"]
    assert classify_tests(tmp_path, base, head, ["gone.py::test_x", "test_a.py"]) == {
        "gone.py::test_x": "unknown", "test_a.py": "unknown"}


def test_renamed_file_and_advanced_base(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    body = "".join(f"def test_{i}():\n    assert {i} >= 0\n\n" for i in range(8))
    commit(tmp_path, {"test_old.py": body, "test_b.py": "def test_b():\n    assert 1\n"})
    git(tmp_path, "checkout", "-qb", "feature")
    git(tmp_path, "mv", "test_old.py", "test_new.py")
    head = commit(tmp_path, {"test_new.py": body + "def test_extra():\n    assert 1\n"})
    git(tmp_path, "checkout", "-q", "main")
    base = commit(tmp_path, {"test_b.py": "def test_b():\n    assert 2\n"})
    found = classify_tests(tmp_path, base, head,
                           ["test_new.py::test_0", "test_new.py::test_extra", "test_b.py::test_b"])
    # test_b changed on main only, so this change did not edit it
    assert list(found.values()) == ["unchanged", "added", "unchanged"]


def test_report_leads_with_the_changes_own_tests(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    base = commit(repo, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "tests/test_calc.py": "from calc import add\n\ndef test_a_identity():\n    assert add(1, 0) == 1\n",
    })
    head = commit(repo, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "tests/test_calc.py": """\
            from calc import add

            def test_a_identity():
                assert add(1, 0) == 1

            def test_fix():
                assert add(1, 1) == 2

            def test_weak():
                assert add(0, 0) == 0
            """,
    })
    out, md = tmp_path / "r.json", tmp_path / "r.md"
    assert main([str(repo), "--base", base, "--head", head,
                 "--json-out", str(out), "--md-out", str(md)]) == 0
    rows = json.loads(out.read_text())["verdicts"]
    assert [(r["test"].split("::")[1], r["change"], r["verdict"]) for r in rows] == [
        ("test_fix", "added", "fix_confirmed"),
        ("test_weak", "added", "passes_both"),
        ("test_a_identity", "unchanged", "passes_both"),
    ]
    text = md.read_text()
    section = text.split("## Tests this change adds or edits")[1].split("\n## ")[0]
    assert "1 of 2 fail on base and pass on head" in section
    assert "test_weak" in section and "test_a_identity" not in section


def test_inherited_methods_follow_their_base_class(tmp_path):
    git(tmp_path, "init", "-q")
    old = """\
        class Mixin:
            def test_shared(self):
                assert 1

            def test_other(self):
                assert 1

        class TestA(Mixin):
            def test_other(self):
                assert 1
        """
    base = commit(tmp_path, {"test_m.py": old})
    head = commit(tmp_path, {"test_m.py": old.replace("assert 1", "assert 2", 2)})
    found = classify_tests(tmp_path, base, head, ["test_m.py::TestA::test_shared", "test_m.py::TestA::test_other"])
    # the mixin's test_shared changed; TestA overrides test_other with an untouched body
    assert list(found.values()) == ["edited", "unchanged"]


def test_names_used_by_decorators(tmp_path):
    git(tmp_path, "init", "-q")
    old = """\
        import pytest
        from helpers import OTHER
        BASE = [1]
        C = [1]
        D = BASE + [2]
        E = []
        E.append(1)
        F = [1]
        if True:
            G = [1]
        BODY_ONLY = 1

        @pytest.mark.parametrize("x", C)
        def test_list(x):
            assert x

        @pytest.mark.parametrize("x", D)
        def test_indirect(x):
            assert x

        @pytest.mark.parametrize("x", E)
        def test_appended(x):
            assert x

        @pytest.mark.parametrize("x", F)
        def test_untouched(x):
            assert x

        @pytest.mark.parametrize("x", G)
        def test_conditional(x):
            assert x

        @pytest.mark.parametrize("x", C)
        class TestMarked:
            def test_m(self, x):
                assert x

        class TestAttr:
            H = [1]

            @pytest.mark.parametrize("x", H)
            def test_h(self, x):
                assert x

        def test_body():
            assert BODY_ONLY
        """
    new = (old.replace("from helpers import OTHER", "from helpers import OTHER, MORE")
           .replace("BASE = [1]", "BASE = [3]")
           .replace("C = [1]\n", "C = [1, 2]\n")
           .replace("E.append(1)", "E.append(2)")
           .replace("G = [1]", "G = [2]")
           .replace("H = [1]", "H = [2]")
           .replace("BODY_ONLY = 1", "BODY_ONLY = 2"))
    base = commit(tmp_path, {"test_p.py": old})
    head = commit(tmp_path, {"test_p.py": new})
    ids = ["test_p.py::" + name for name in (
        "test_list", "test_indirect", "test_appended", "test_untouched", "test_conditional",
        "TestMarked::test_m", "TestAttr::test_h", "test_body")]
    assert list(classify_tests(tmp_path, base, head, ids).values()) == [
        "edited", "edited", "edited", "unchanged", "edited", "edited", "edited", "unchanged"]


def test_calls_on_imported_names_do_not_edit_marked_tests(tmp_path):
    git(tmp_path, "init", "-q")
    old = """\
        import pytest

        @pytest.mark.slow
        def test_marked():
            assert 1
        """
    new = old.replace("import pytest\n", 'import pytest\n        pytest.importorskip("json")\n')
    base = commit(tmp_path, {"test_i.py": old})
    head = commit(tmp_path, {"test_i.py": new})
    assert classify_tests(tmp_path, base, head, ["test_i.py::test_marked"]) == {"test_i.py::test_marked": "unchanged"}
