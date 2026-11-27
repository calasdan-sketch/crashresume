import sys
import textwrap

from crashresume.cli import main


def _mod(tmp_path, monkeypatch, body):
    (tmp_path / "myagent.py").write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("myagent", None)


GOOD = """
    STORES = {}
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
            self.done = STORES.setdefault(ctx.run_id, set())
        def step(self, x):
            if x in self.done or ("c:" + x) in ctx_keys(self.ctx):
                self.done.add(x); return
            self.ctx.effect("c", x, key="c:" + x)
            self.done.add(x)
        def state(self):
            return sorted(self.done)
    def ctx_keys(ctx):
        return ctx.effects.keys()
"""
BAD = """
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
        def step(self, x):
            self.ctx.effect("c", x, key="c:" + x)
"""


def test_check_pass(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, GOOD)
    assert main(["check", "myagent:Agent", "--inputs", "a,b"]) == 0
    assert "PASS" in capsys.readouterr().out


def test_check_fail_explains(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, BAD)
    assert main(["check", "myagent:Agent", "--inputs", "a,b"]) == 1
    assert "twice" in capsys.readouterr().out


def test_check_bad_target(capsys):
    assert main(["check", "nope_mod:Agent", "--inputs", "a"]) == 2
    assert "could not import" in capsys.readouterr().err


def test_check_bad_syntax(capsys):
    assert main(["check", "nocolon", "--inputs", "a"]) == 2
    assert "module:factory" in capsys.readouterr().err


def test_check_prints_one_line_verdict(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, GOOD)
    main(["check", "myagent:Agent", "--inputs", "a,b"])
    assert "ok: no crash-safety findings" in capsys.readouterr().out
    _mod(tmp_path, monkeypatch, BAD)
    main(["check", "myagent:Agent", "--inputs", "a,b"])
    assert (
        "needs attention: fix the findings above, then re-run: crashresume check myagent:Agent"
        in capsys.readouterr().out
    )


def test_check_import_error_in_user_module_is_one_line(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, "raise ValueError('boom')\n")
    assert main(["check", "myagent:Agent", "--inputs", "a"]) == 2
    err = capsys.readouterr().err
    assert "ValueError" in err and "boom" in err and "Traceback" not in err


def test_check_syntax_error_in_user_module_is_one_line(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, "def (\n")
    assert main(["check", "myagent:Agent", "--inputs", "a"]) == 2
    assert "SyntaxError" in capsys.readouterr().err


def test_check_empty_inputs_is_a_setup_error(tmp_path, monkeypatch, capsys):
    _mod(tmp_path, monkeypatch, GOOD)
    assert main(["check", "myagent:Agent", "--inputs", ""]) == 2
    assert "inputs" in capsys.readouterr().err
