"""What a seat sees and says: the brief, the board, the CLI, and model seats."""
import json
import re
import threading
import subprocess

import pytest

from vibe import board, cli, game as gamemod, mapviz, run
from vibe.game import Match
from vibe.game import normalize
from vibe.run import Runner, Seat, call_openai, parse_reply


@pytest.fixture
def games(tmp_path, monkeypatch):
    monkeypatch.setattr(gamemod, "GAMES", tmp_path)
    return tmp_path


def token(match, power):
    return match.config["seats"][power]


# -- the brief and the board ------------------------------------------------ #
def test_brief_fits_one_screen_and_hides_the_machinery(games):
    m = Match.create("b", press="full")
    text = cli.brief(m, "FRANCE")
    assert len(text.splitlines()) <= 45
    assert token(m, "FRANCE") in text and token(m, "ENGLAND") not in text
    for word in ("python", "venv", "git", "pending", "games/", "encrypt", "key"):
        assert word not in text.lower().replace("--seat", "")
    for cmd in ("board", "submit", "wait", "send", "inbox"):
        assert f" {cmd} --seat" in text


def test_gunboat_brief_has_three_commands(games):
    text = cli.brief(Match.create("g"), "ITALY")
    assert text.count("--seat") == 3 and "send" not in text


def test_board_shows_legal_moves_and_outcomes(games):
    m = Match.create("o")
    m.submit("FRANCE", ["A PAR - BUR"])
    m.submit("GERMANY", ["A MUN - BUR"])
    m.advance(force=True)
    text = board.render(m, "FRANCE")
    assert "\nA PAR - BUR   # empty\n" in text and "\nA PAR H\n" in text
    assert "A PAR - BUR → bounced" in text
    assert "GERMANY: A MUN - BUR" in text


def test_board_never_shows_another_powers_mail(games):
    m = Match.create("m", press="full")
    m.send("ENGLAND", ["GERMANY"], "secret plan")
    assert "secret plan" not in board.render(m, "FRANCE", inbox=True)
    assert "secret plan" in board.render(m, "GERMANY", inbox=True)


# -- the CLI as a player uses it -------------------------------------------- #
def test_cli_submit_wait_loop(games, capsys):
    m = Match.create("c", max_year=1901)
    for p in gamemod.POWERS:
        if p != "FRANCE":
            m.submit(p, [], ready=True)
    t = token(m, "FRANCE")
    assert cli.main(["submit", "--seat", t, "F BRE - LON"]) == 1
    assert "not legal" in capsys.readouterr().out
    assert cli.main(["submit", "--seat", t, "A PAR - BUR; F BRE - MAO"]) == 0
    assert cli.main(["wait", "--seat", t, "--timeout", "5"]) == 0
    out = capsys.readouterr().out
    assert "S1901M has resolved" in out and "F1901M" in out


def test_cli_wait_refuses_before_submitting(games, capsys):
    m = Match.create("w")
    assert cli.main(["wait", "--seat", token(m, "FRANCE")]) == 1
    assert "not submitted" in capsys.readouterr().out


def test_bad_token_is_a_clean_error(games, capsys):
    Match.create("x")
    assert cli.main(["board", "--seat", "deadbeef"]) == 2
    assert "no seat" in capsys.readouterr().err


# -- reading model replies -------------------------------------------------- #
def test_parse_reply_takes_last_fenced_block_and_routes_lines():
    r = parse_reply("<think>maybe A PAR - PIC</think>\n"
                    "TO ENGLAND: DMZ the channel?\n**TO GERMANY, ITALY:** hello\n"
                    "```\nA PAR - GAS\n```\nfinal:\n```\n1. A PAR - BUR\n- F BRE - MAO  # go\n```")
    assert r.orders == ["A PAR - BUR", "F BRE - MAO"]
    assert r.mail == [(["ENGLAND"], "DMZ the channel?"), (["GERMANY", "ITALY"], "hello")]


def test_parse_reply_bare_lines_and_think_only():
    assert parse_reply("I'll go\nA PAR - BUR\nF BRE H").orders == ["A PAR - BUR", "F BRE H"]
    assert parse_reply("<think>```\nA PAR - BUR\n```</think>").orders == ["A PAR - BUR"]


def test_fences_on_the_same_line_unclosed_or_after_drafts():
    assert parse_reply("Plan: A BUD - GAL maybe\n```A BUD - SER\nF TRI H```").orders == [
        "A BUD - SER", "F TRI H"]
    assert parse_reply("A VIE - TYR is tempting\n```text\nA VIE - GAL\n```").orders == [
        "A VIE - GAL"]
    cut = "draft:\n```\nA PAR - PIC\n```\nbetter:\n```\nA PAR - BUR\nF BRE"
    assert parse_reply(cut).orders == ["A PAR - BUR"]        # half an order is not one
    assert parse_reply("```\nTO ENGLAND: hi\n```\nA PAR H").orders == ["A PAR H"]


def test_a_unit_written_as_a_label_still_reads():
    assert normalize("F LON: F LON - NTH") == normalize("F LON: - NTH") == "F LON - NTH"
    assert normalize("F LON: H") == "F LON H" and normalize("A PAR - BUR,") == "A PAR - BUR"


def test_reasoning_only_reply_is_used():
    seat = Seat("openai", "m", "http://x/v1")
    fake = lambda url, h, p, t: {"choices": [{"message": {
        "content": "", "reasoning_content": "```\nA PAR - BUR\n```"}}]}
    text = call_openai(seat, "sys", "prompt", None, 100, 5, transport=fake)
    assert parse_reply(text).orders == ["A PAR - BUR"]


def test_openai_request_shape():
    seen = {}

    def fake(url, headers, payload, timeout):
        seen.update(url=url, headers=headers, payload=payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    call_openai(Seat("openai", "qwen", "http://h/v1", "k"), "sys", "hi", None, 50, 5,
                transport=fake)
    assert seen["url"] == "http://h/v1/chat/completions"
    assert seen["headers"] == {"Authorization": "Bearer k"}
    assert seen["payload"]["messages"][0] == {"role": "system", "content": "sys"}


def test_seat_specs():
    assert run.parse_seat("qwen3:8b", "http://h/v1", "").base_url == "http://h/v1"
    s = run.parse_seat("openai:llama@http://o/v1/", "", "")
    assert (s.model, s.base_url) == ("llama", "http://o/v1")
    assert run.parse_seat("claude:sonnet", "", "").kind == "claude"
    assert run.parse_seat("agent", "", "").kind == "agent"


# -- the runner ------------------------------------------------------------- #
def test_fake_seats_play_a_full_press_game_to_the_cap(games):
    m = Match.create("f", press="full", max_year=1902)
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    Runner(m, seats, seed=3, log=lambda *_: None).play()
    assert m.ended() == "year cap 1902"
    assert (m.path / "history" / "F1902M.json").exists()


def test_a_seat_with_no_usable_reply_holds_after_one_finishing_call(games):
    m = Match.create("h")
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["FRANCE"] = Seat("openai", "m", "http://x/v1")
    calls = []

    def fake(seat, system, prompt, image, max_tokens, timeout, **kw):
        calls.append((prompt, max_tokens))
        return run.Answer.of("I am not sure what to do.")

    runner = Runner(m, seats, seed=1, log=lambda *_: None)
    import vibe.run as r
    orig = r.call_openai
    r.call_openai = fake
    try:
        runner.phase()
    finally:
        r.call_openai = orig
    assert len(calls) == 2 and "had no orders in a fenced code block" in calls[1][0]
    assert calls[1][1] == run.FINISH_TOKENS and calls[0][1] == runner.max_tokens
    assert json.loads((m.path / "history" / "S1901M.json").read_text())["orders"]["FRANCE"] == []
    assert runner.stats == {"finishes": 1, "held": 1}


def test_a_cut_off_reply_is_finished_not_redone(games, monkeypatch):
    m = Match.create("cut")
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["ENGLAND"] = Seat("openai", "m", "http://x/v1")
    prompts, lines = [], []

    def fake(seat, system, prompt, image, max_tokens, timeout, **kw):
        prompts.append(prompt)
        if len(prompts) == 1:
            return run.Answer.of("", "Long thought: the fleet should go north. This means",
                                 "length", 8000)
        return run.Answer.of("```\nF LON - NTH\nF EDI - NWG\nA LVP - YOR\n```", tokens=40)

    monkeypatch.setattr(run, "call_openai", fake)
    runner = Runner(m, seats, seed=1, log=lines.append)
    runner.play(max_phases=1)
    finish = prompts[1]
    assert finish.startswith(prompts[0])                    # cache-friendly prefix
    assert "the fleet should go north. This means" in finish   # its reasoning is kept
    assert "cut off at the length limit" in finish
    assert m.history("S1901M")["orders"]["ENGLAND"] == ["F LON - NTH", "F EDI - NWG", "A LVP - YOR"]
    assert any("3 order(s) [+finish 40 tok, cut off]" in l for l in lines)
    assert lines[-1].startswith("Finishing calls: 1 (1 gave usable orders). Seats that held: 0")


def test_stream_reports_finish_reason_and_usage(monkeypatch):
    class Stream:
        headers = {"Content-Type": "text/event-stream"}
        lines = [b'data: {"choices":[{"delta":{"content":"So the plan"}}]}\n',
                 b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n',
                 b'data: {"choices":[],"usage":{"completion_tokens":8000}}\n',
                 b"data: [DONE]\n"]
        def __iter__(self): return iter(self.lines)
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(run.urllib.request, "urlopen", lambda req, timeout: Stream())
    a = call_openai(Seat("openai", "m", "http://h/v1"), "s", "p", None, 10, 5)
    assert a == "So the plan" and a.cut_off and a.cost() == "8000 tok"
    assert run.Answer.of("x" * 40).cost() == "~10 tok"


# -- the picture ------------------------------------------------------------ #
def test_board_svg_is_labelled_and_keyed(games):
    svg = mapviz.board_svg(Match.create("s").load())
    assert 'id="ProvinceLabels"' in svg and "FRANCE — 3" in svg
    assert 'class="labeltext24"' not in svg


# -- hosting ---------------------------------------------------------------- #
def test_check_endpoint_reports_down_and_missing_model(monkeypatch):
    down = run.check_endpoint(Seat("openai", "m", "http://127.0.0.1:9/v1"))
    assert not down[0] and down[1].startswith("endpoint DOWN")

    class Resp:
        def __init__(self, body): self.body = body
        def read(self): return json.dumps(self.body).encode()
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(run.urllib.request, "urlopen",
                        lambda req, timeout: Resp({"data": [{"id": "flint"}]}))
    ok, line = run.check_endpoint(Seat("openai", "qwen", "http://h/v1"))
    assert not ok and "It serves: flint" in line
    monkeypatch.setattr(run, "_post", lambda *a: {"choices": []})
    assert run.check_endpoint(Seat("openai", "flint", "http://h/v1")) == \
        (True, "endpoint OK: flint @ http://h/v1")


def test_new_remembers_the_model_for_run(games, monkeypatch, capsys):
    monkeypatch.setattr(run, "check_endpoint", lambda seat: (True, "endpoint OK: x"))
    assert cli.main(["new", "r", "--model", "flint", "--base-url", "http://h/v1/"]) == 0
    out = capsys.readouterr().out
    assert "endpoint OK" in out and out.rstrip().endswith("dip run r")
    assert Match.open("r").config["run"] == {"model": "flint", "base_url": "http://h/v1"}


def test_streamed_reply_is_reassembled_and_idle_timeout_is_explained(monkeypatch):
    class Stream:
        headers = {"Content-Type": "text/event-stream"}
        lines = [b'data: {"choices":[{"delta":{"reasoning_content":"thinking "}}]}\n',
                 b'data: {"choices":[{"delta":{"content":"```\\nA PAR"}}]}\n',
                 b'data: {"choices":[{"delta":{"content":" - BUR\\n```"}}]}\n',
                 b"data: [DONE]\n"]
        def __iter__(self): return iter(self.lines)
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(run.urllib.request, "urlopen", lambda req, timeout: Stream())
    text = call_openai(Seat("openai", "m", "http://h/v1"), "s", "p", None, 10, 5)
    assert parse_reply(text).orders == ["A PAR - BUR"]

    def silent(req, timeout):
        raise TimeoutError("timed out")
    monkeypatch.setattr(run.urllib.request, "urlopen", silent)
    with pytest.raises(TimeoutError, match="no tokens for 5s"):
        call_openai(Seat("openai", "m", "http://h/v1"), "s", "p", None, 10, 5)


# -- nothing a seat might copy is an illegal order -------------------------- #
def _listed_orders(text):
    section = text.split("## Your orders this phase", 1)[1].split("\n## ", 1)[0]
    return [l for l in section.splitlines() if l[:2] in ("A ", "F ")]


@pytest.mark.parametrize("power", gamemod.POWERS)
def test_every_listed_line_and_example_is_a_legal_order(games, power):
    from vibe.game import check_orders
    m = Match.create(f"l{power}")
    game = m.load()
    lines = _listed_orders(board.render(m, power))
    assert lines and all(check_orders(game, power, [l]).ok for l in lines)
    fmt = run.orders_format(m, power)
    assert "```" not in fmt and not parse_reply(fmt).orders   # nothing to echo back
    assert all(u in fmt for u in game.powers[power].units)


def test_annotated_and_arrow_lines_still_parse(games):
    m = Match.create("a")
    assert m.submit("GERMANY", ["A MUN - BUR   # GERMANY A is there", "A BER → KIE"]).ok


def test_finishing_call_restates_errors_and_units(games, monkeypatch):
    m = Match.create("rr")
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["ITALY"] = Seat("openai", "m", "http://x/v1")
    prompts = []

    def fake(seat, system, prompt, image, max_tokens, timeout, **kw):
        prompts.append(prompt)
        return run.Answer.of("```\nA PAR - BUR\n```" if len(prompts) == 1 else "```\nA VEN H\n```")

    monkeypatch.setattr(run, "call_openai", fake)
    Runner(m, seats, seed=1, log=lambda *_: None).phase()
    tail = prompts[1].split("Your reply so far:")[1]
    assert "could not be used" in tail and "nothing to order at PAR" in tail
    assert "Your units: F NAP, A ROM, A VEN" in tail
    assert "```" not in tail.split(">>>")[1]                 # no example to copy
    assert m.history("S1901M")["orders"]["ITALY"] == ["A VEN H"]
    told = board.render(m, "ITALY").split("## How your last orders went")[1]
    assert "A PAR - BUR — you had nothing to order at PAR" in told
    assert "could not be used" not in board.render(m, "FRANCE")   # private to Italy


def test_a_move_to_a_province_it_does_not_border_says_so(games):
    m = Match.create("adj")
    checked = gamemod.check_orders(m.load(), "FRANCE", ["A PAR - BEL", "F BRE H"])
    assert checked.refused == ["A PAR - BEL — not a legal order: PAR does not border BEL"]
    m.submit("FRANCE", ["F BRE H"], partial=True, refused=checked.refused)
    m.advance(force=True)
    told = board.render(m, "FRANCE").split("## How your last orders went")[1]
    assert "All 1 of your S1901M orders succeeded." in told
    assert "could not be used" in told and "PAR does not border BEL" in told


def test_cli_refuses_orders_written_for_a_phase_that_resolved(games, capsys):
    m = Match.create("late")
    t = token(m, "FRANCE")
    cli.main(["board", "--seat", t])                # FRANCE looks at S1901M
    m.advance(force=True)                           # ...which resolves meanwhile
    capsys.readouterr()
    assert cli.main(["submit", "--seat", t, "A PAR - BUR"]) == 1
    assert "S1901M has already resolved" in capsys.readouterr().out
    assert cli.main(["submit", "--seat", t, "A PAR - BUR"]) == 0   # now it has seen F1901M


def test_status_says_a_phase_resolved_with_seats_missing(games, capsys):
    m = Match.create("miss")
    m.submit("FRANCE", [])
    m.advance(force=True)
    cli.main(["status", "miss"])
    assert "S1901M resolved (forced) with 6 seat(s) missing" in capsys.readouterr().out


def test_board_lists_every_supply_centre_by_owner(games):
    m = Match.create("sc")
    m.submit("FRANCE", ["A MAR - SPA"])
    m.advance(force=True)                            # a French army in neutral Spain
    text = board.render(m, "ITALY").split("## Supply centres (34; 18 wins)\n")[1].split("\n\n")[0]
    rows = text.splitlines()
    assert rows[0].startswith("- RUSSIA: 4 centres, 4 units — MOS, SEV, STP, WAR")
    assert "- ITALY: 3 centres, 3 units ← you — NAP, ROM, VEN" in rows
    assert rows[-1].startswith("- neutral: 12 — BEL, BUL, DEN,") and "SPA (FRANCE A there)" in rows[-1]
    assert sum(len(r.split(" — ")[1].split(", ")) for r in rows) == 34


def test_moves_say_what_is_there_and_which_of_your_units_can_support_them(games):
    text = board.render(Match.create("near"), "AUSTRIA")
    assert "\nA BUD - GAL   # empty\n    A VIE S A BUD - GAL\n" in text
    assert "\nF TRI - VEN   # ITALY centre, ITALY A there\n" in text
    assert "\nA VIE - TRI   # your centre, your F there\n" in text
    assert "## Around you" not in text
    assert board._no_coast("F BLA - BUL/EC") == "F BLA - BUL"

def test_claude_seats_report_real_tokens(monkeypatch):
    out = json.dumps({"result": "```\nA PAR H\n```", "stop_reason": "max_tokens",
                      "total_cost_usd": 0.01, "usage": {
                          "input_tokens": 5, "cache_creation_input_tokens": 100,
                          "cache_read_input_tokens": 900, "output_tokens": 40}})
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=out, stderr=""))
    a = run.call_claude(run.Seat("claude", "haiku"), "sys", "prompt", None, 100, 10)
    assert a == "```\nA PAR H\n```" and a.cut_off
    assert (a.read, a.tokens, a.usd, a.estimated) == (1005, 40, 0.01, False)


def test_reasoning_lines_are_not_orders():
    thinking = ("A TUS - VEN is legal? List: A TUS - PIE, A TUS - ROM\n"
                "F KIE - BAL? Or F KIE - DEN? Or F KIE H?\n"
                "F EDI: F EDI - CLY, F EDI - NTH, F EDI H\n"
                "A MUN - BUR is in legal list? yes\n")
    assert parse_reply(thinking).orders == []
    assert parse_reply("```\nA MUN - BUR (to bounce)\nF KIE: F KIE - DEN\n"
                       "A ROM S A NAP - APU\nF NAP C A ROM - TUN\n```").orders == [
        "A MUN - BUR", "F KIE: F KIE - DEN", "A ROM S A NAP - APU", "F NAP C A ROM - TUN"]


def test_units_the_finishing_call_leaves_out_keep_their_first_order(games, monkeypatch):
    m = Match.create("merge")
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["ENGLAND"] = Seat("openai", "m", "http://x/v1")
    replies = iter([run.Answer.of("```\nF LON - NTH\nF EDI - LON\nA LVP - YOR\n```"),
                    run.Answer.of("```\nF EDI - NWG\n```")])
    monkeypatch.setattr(run, "call_openai", lambda *a, **k: next(replies))
    Runner(m, seats, seed=1, log=lambda *_: None).play(max_phases=1)
    assert sorted(m.history("S1901M")["orders"]["ENGLAND"]) == [
        "A LVP - YOR", "F EDI - NWG", "F LON - NTH"]


def test_unfenced_reasoning_keeps_each_units_last_mention():
    thinking = ("Maybe F EDI - NWG? Or:\nF EDI - NTH\nF LON - ENG\nA LVP - YOR\n"
                "On reflection the order set:\nF EDI - CLY\nF LON - ENG\nA LVP - WAL\n")
    assert parse_reply(thinking).orders == ["F EDI - CLY", "F LON - ENG", "A LVP - WAL"]
    fenced = "```\nF EDI - NTH\nF EDI - CLY\n```"
    assert parse_reply(fenced).orders == ["F EDI - NTH", "F EDI - CLY"]   # still a conflict


def test_after_a_winter_the_board_still_shows_the_last_moves(games):
    m = Match.create("moves")
    for orders in (["A MAR - SPA"], ["A SPA H"], ["A MAR B"]):
        for p in m.owing(m.load()):
            if p != "FRANCE":
                m.submit(p, [], ready=True)
        m.submit("FRANCE", orders, ready=True)
    assert m.phase() == "S1902M"
    last = board.render(m, "GERMANY").split("## Last moves\n")[1].split("\n\n")[0]
    assert last.startswith("_F1901M:_\n- FRANCE: A SPA H")
    assert "_Then W1901A:_ FRANCE A MAR B" in last


# -- notebooks, carry-over notes and the match log --------------------------- #
def test_a_notes_block_is_the_notebook_not_orders():
    text = ("TO ENGLAND: Channel stays empty?\n```notes\nPromised ENGLAND: no F ENG.\n"
            "Next: A PAR - BUR\n```\nthinking...\n```\nA PAR H\n```")
    r = parse_reply(text)
    assert r.orders == ["A PAR H"] and "Promised ENGLAND" in r.notes
    assert r.mail == [(["ENGLAND"], "Channel stays empty?")]
    after = parse_reply("```\nA PAR H\n```\n```notes\nA PAR - BUR in fall\n```")
    assert after.orders == ["A PAR H"] and after.notes == "A PAR - BUR in fall"


def _scripted_france(monkeypatch):
    def reply(seat, system, prompt, *a, **k):
        if "The game is over" in prompt:
            return run.Answer.of("Open to Burgundy; England kept the Channel deal.")
        if "Negotiation round" in prompt:
            return run.Answer.of("TO ENGLAND: hi\n```notes\nPromised ENGLAND the Channel.\n```")
        return run.Answer.of("```notes\nKeep the Channel promise.\n```\n"
                             "```\nA PAR H\nA MAR H\nF BRE H\n```")
    monkeypatch.setattr(run, "call_claude", reply)


def test_notebook_carry_over_and_log_across_two_matches(games, monkeypatch):
    _scripted_france(monkeypatch)
    m = Match.create("first", press="full", max_year=1901, carry_over=True)
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["FRANCE"] = Seat("claude", "haiku")
    runner = Runner(m, seats, seed=2, rounds=1, log=lambda *_: None)
    runner.play(max_phases=1)
    board_fr = board.render(m, "FRANCE")
    assert "## Your notebook (only you see this)\nKeep the Channel promise." in board_fr
    assert "Channel" not in board.render(m, "ENGLAND")
    log = (m.path / "log.md").read_text()
    assert "## S1901M" in log and "### Orders" in log
    assert "Seats: AUSTRIA fake" in log and "FRANCE haiku" in log
    assert "ENGLAND: hi" not in log and "Channel" not in log     # private until the end

    runner.play()
    assert m.ended()
    assert "England kept the Channel deal" in m.carried("FRANCE") and not m.carried("ENGLAND")
    log = (m.path / "log.md").read_text()
    assert "## Game over" in log and "### Carry-over notes from FRANCE" in log and "Centres: " in log
    assert "FRANCE → ENGLAND: hi" in log and "### Notebooks" in log
    runner.play()                                   # a rerun leaves no second entry
    m._set_config(carried_from=[])                     # nor does a crash before the config
    assert not m.add_carry_over("FRANCE", "again")
    assert m.carried("FRANCE").count("## first") == 1

    nxt = Match.create("second", carry_over=True)
    assert "## Notes from earlier players of FRANCE" in board.render(nxt, "FRANCE")
    assert "earlier players" not in board.render(nxt, "ENGLAND")
    nxt.advance(force=True)
    assert "earlier players" not in board.render(nxt, "FRANCE")   # opening only


def test_agent_seats_leave_carry_over_notes_once_after_the_game(games, capsys):
    m = Match.create("agentnotes", max_year=1901, carry_over=True)
    tok = token(m, "ITALY")
    assert cli.main(["carry-over", "--seat", tok, "too soon"]) == 1
    while not m.ended():
        m.advance(force=True)
    capsys.readouterr()
    cli.main(["board", "--seat", tok])
    assert f"carry-over --seat {tok}" in capsys.readouterr().out
    assert cli.main(["carry-over", "--seat", tok, "Lepanto", "works."]) == 0
    assert "Lepanto works." in m.carried("ITALY")
    assert cli.main(["carry-over", "--seat", tok, "again"]) == 1
    capsys.readouterr()
    cli.main(["board", "--seat", tok])
    assert "carry-over --seat" not in capsys.readouterr().out


def test_carry_over_notes_are_off_unless_the_match_asks(games, monkeypatch, capsys):
    _scripted_france(monkeypatch)
    m = Match.create("plain", max_year=1901)
    seats = {p: Seat("fake") for p in gamemod.POWERS}
    seats["FRANCE"] = Seat("claude", "haiku")
    Runner(m, seats, seed=2, log=lambda *_: None).play()
    assert m.ended() and not m.carried("FRANCE")
    assert not (m.path.parent / "_carry_over").exists()
    tok = token(m, "FRANCE")
    capsys.readouterr()
    cli.main(["board", "--seat", tok])
    assert "carry-over" not in capsys.readouterr().out
    assert cli.main(["carry-over", "--seat", tok, "hello"]) == 1
    assert not m.add_carry_over("FRANCE", "hello")


def test_france_vs_austria_plays_with_two_powers(games, capsys):
    m = Match.create("fa", map_name="standard_france_austria", max_year=1903)
    assert m.powers == ("AUSTRIA", "FRANCE")
    assert sorted(f.stem for f in cli.write_briefs(m)) == ["AUSTRIA", "FRANCE"]
    assert cli.brief(m, "FRANCE").count("Two players") == 1
    text = board.render(m, "FRANCE")
    assert "neutral: 28" in text and "ENGLAND" not in text
    seats = {p: Seat("fake") for p in m.powers}
    Runner(m, seats, seed=4, log=lambda *_: None).play()
    assert m.ended() and m.history("S1901M")["resolved"] == "everyone ready"
    assert set(m.history("S1901M")["orders"]) == {"AUSTRIA", "FRANCE"}


def test_model_seats_are_told_how_many_opponents_there_are(games):
    assert "against six other players" in run.system_prompt(Match.create("s7"), "FRANCE")
    fa = Match.create("s2", map_name="standard_france_austria")
    assert "against one other player" in run.system_prompt(fa, "FRANCE")


def test_winter_asks_for_builds_not_a_line_per_unit(games):
    m = Match.create("wb")
    m.submit("FRANCE", ["A MAR - SPA"]); m.advance(force=True)
    m.submit("FRANCE", ["A SPA H"]); m.advance(force=True)
    assert m.phase() == "W1901A"
    fmt = run.orders_format(m, "FRANCE")
    assert "up to 1 build(s)" in fmt and "one line per unit" not in fmt
    assert "```" not in fmt and not parse_reply(fmt).orders


# -- warnings and convoys ---------------------------------------------------- #
def position(match, phase, units, centres=None):
    """Put `match` at `phase` with these units (and centres) only."""
    game = match.load()
    game.set_current_phase(phase)
    game.clear_units()
    for power, us in units.items():
        game.set_units(power, us)
    for power, cs in (centres or {}).items():
        game.set_centers(power, cs, reset=True)
    match.save(game)
    return game


def test_warnings_name_orders_that_undo_each_other(games):
    m = Match.create("w")
    g = position(m, "S1904M", {"TURKEY": ["A BUL", "F GRE", "A SMY", "A CON"]})
    warn = lambda *o: board.warnings(g, "TURKEY", list(o))
    void = warn("A BUL S F GRE", "F GRE - ALB")          # vendors-1220, S1904M
    assert len(void) == 1 and "support does nothing" in void[0]
    assert "staying there" in warn("A SMY - CON")[0]
    assert not warn("A BUL S F GRE", "F GRE H")
    assert not warn("A SMY - CON", "A CON - ANK")
    assert not warn("A SMY - ANK", "A CON - ANK")        # a self-bounce can be deliberate
    assert not warn("A BUL S A RUM - SER")               # not our unit: can't know
    assert "ordered the other way" in warn("A SMY - CON", "A CON - SMY")[0]
    g = position(m, "S1904M", {"FRANCE": ["F MAO", "A GAS"]})
    assert "does nothing" in board.warnings(                # wrong coast: void
        g, "FRANCE", ["F MAO - SPA/SC", "A GAS S F MAO - SPA/NC"])[0]
    g = position(m, "S1904M", {"TURKEY": ["F CON", "F GRE"]})           # but this one counts
    assert not board.warnings(g, "TURKEY", ["F CON - BUL/SC", "F GRE S F CON - BUL/EC"])
    g = position(m, "S1904M", {"FRANCE": ["F MAO", "A GAS"]})
    assert "A GAS S F MAO - SPA/" not in board._orders_section(g, "FRANCE")


def test_convoy_warnings(games):
    g = position(Match.create("c"), "S1902M", {"ITALY": ["A TUN", "F ION"]})
    assert "don't complete the convoy" in board.warnings(g, "ITALY", ["A TUN - GRE VIA"])[0]
    assert not board.warnings(g, "ITALY", ["A TUN - GRE VIA", "F ION C A TUN - GRE"])
    assert "convoy does nothing" in board.warnings(g, "ITALY", ["A TUN H", "F ION C A TUN - GRE"])[0]
    g = position(Match.create("c2"), "S1902M", {"ENGLAND": ["A LON", "F ENG", "F MAO"]})
    half = ["A LON - POR VIA", "F ENG C A LON - POR"]
    assert "don't complete the convoy" in board.warnings(g, "ENGLAND", half)[0]
    assert not board.warnings(g, "ENGLAND", [*half, "F MAO C A LON - POR"])
    assert not board.warnings(g, "ENGLAND", ["A LON - WAL VIA"])              # it walks
    g = position(Match.create("c3"), "S1902M", {"ENGLAND": ["A LON", "A WAL", "F ENG"]})
    swap = ["A LON - WAL", "A WAL - LON"]                # carried, even without VIA
    assert not board.warnings(g, "ENGLAND", [*swap, "F ENG C A LON - WAL"])
    assert len(board.warnings(g, "ENGLAND", swap)) == 2


def test_no_warning_contradicts_an_ally_who_carries_the_army(games):
    """Full press: each of these succeeds if the ally convoys as agreed."""
    g = position(Match.create("ally"), "F1902M",
                 {"FRANCE": ["A BEL", "A HOL", "A BUR", "F ENG"], "ENGLAND": ["F NTH"]},
                 {"FRANCE": ["PAR", "MAR", "BRE", "BEL", "HOL"]})
    assert not board.warnings(g, "FRANCE", ["A BEL - YOR VIA", "F ENG - BEL", "A BUR S F ENG - BEL"])
    assert not board.warnings(g, "FRANCE", ["A BEL - HOL VIA", "A HOL - BEL"])
    assert "does nothing" in board.warnings(g, "FRANCE", ["A BEL H", "A BUR S A BEL - HOL"])[0]
    g = position(Match.create("ally2"), "F1902M", {"ENGLAND": ["A LON", "F EDI", "F LVP", "F NTH"],
                                                   "FRANCE": ["F ENG"]},
                 {"ENGLAND": ["LON", "EDI", "LVP", "NWY", "DEN"]})
    said = board.warnings(g, "ENGLAND", ["A LON - BEL VIA", "F NTH S A LON - BEL"])
    assert len(said) == 1 and "unless another power's fleet does" in said[0]


def test_fall_note_when_no_home_centre_will_be_free_to_build(games, capsys):
    m = Match.create("h")
    units = {"GERMANY": ["A BER", "A KIE", "A MUN", "F DEN"]}
    centres = {"GERMANY": ["BER", "KIE", "MUN", "DEN", "HOL"]}
    g = position(m, "F1905M", units, centres)
    said = board.build_note(g, "GERMANY", ["A BER H"])
    assert "plan to build in Winter?" in said
    assert not board.build_note(g, "GERMANY", ["A MUN - BUR"])                  # vacates one
    assert board.build_note(g, "GERMANY", ["A BER - KIE", "A KIE - MUN", "A MUN - BER"])
    g = position(m, "F1905M", units, {"GERMANY": ["BER", "KIE", "MUN", "DEN"]})
    assert not board.build_note(g, "GERMANY", [])                               # no build coming
    g = position(m, "S1905M", units, centres)
    assert not board.build_note(g, "GERMANY", [])                               # time yet
    g = position(m, "F1905M", units, centres)                                # never holds up `wait`
    seat = ["--seat", token(m, "GERMANY")]
    cli.main(["submit", *seat, "A BER H"])
    assert "plan to build in Winter?" in capsys.readouterr().out
    cli.main(["wait", *seat, "--timeout", "0s"])
    assert m.phase() != "F1905M"


def test_winter_says_when_builds_are_lost(games):
    m = Match.create("l")
    g = position(m, "W1905A", {"GERMANY": ["A BER", "A KIE", "A MUN"]},
                 {"GERMANY": ["BER", "KIE", "MUN", "DEN", "HOL"]})
    assert "2 more centres than units, but cannot build" in board._orders_section(g, "GERMANY")


def test_convoys_by_other_powers_fleets_take_one_line(games):
    m = Match.create("v")
    g = position(m, "F1902M", {"AUSTRIA": ["A GRE"], "ITALY": ["F ION"], "TURKEY": ["F AEG"]},
                 {"AUSTRIA": ["GRE"], "ITALY": ["TUN", "NAP"], "TURKEY": ["SMY"]})
    text = board._orders_section(g, "AUSTRIA")
    line = [l for l in text.splitlines() if "VIA" in l]
    assert len(line) == 1 and line[0].startswith("# A GRE - <to> VIA") and "TUN" in line[0]
    reach = board._reach(g, "AUSTRIA")
    assert "- TUN" not in reach and "Only by a convoy" in reach and "TUN" in reach
    assert m.submit("AUSTRIA", ["A GRE - TUN VIA"]).ok                        # still legal
    # With your own fleet it is an ordinary option, listed in full.
    g = position(m, "F1902M", {"ITALY": ["A GRE", "F ION"]}, {"ITALY": ["NAP"]})
    assert "\nA GRE - TUN VIA   #" in board._orders_section(g, "ITALY")
    assert "A GRE (convoy)" in board._reach(g, "ITALY")


def test_board_names_dislodged_units(games):
    m = Match.create("d")
    position(m, "S1905M", {"RUSSIA": ["A SER"], "TURKEY": ["A BUL", "A GRE"]})
    m.submit("TURKEY", ["A BUL - SER", "A GRE S A BUL - SER"])
    m.advance(force=True)
    assert "- Dislodged, to retreat or disband: A SER" in board.render(m, "RUSSIA")


def test_wait_stops_once_for_warnings(games, capsys):
    m = Match.create("s", deadline_s=0)
    position(m, "S1904M", {"TURKEY": ["A BUL", "F GRE"], "ITALY": ["F NAP"]})
    seat = ["--seat", token(m, "TURKEY")]
    cli.main(["board", *seat])
    assert cli.main(["submit", *seat, "A BUL S F GRE", "F GRE - ALB"]) == 0
    assert "support does nothing" in capsys.readouterr().out
    wait = lambda: (cli.main(["wait", *seat, "--timeout", "0s"]), capsys.readouterr().out)[1]
    assert "support does nothing" in wait() and "TURKEY" not in m.readied()
    # The same orders again, as a chained `submit; wait` would: no second stop.
    cli.main(["submit", *seat, "A BUL S F GRE", "F GRE - ALB"])
    capsys.readouterr()
    assert "support does nothing" not in wait() and "TURKEY" in m.readied()
    # New orders are not Ready until `wait`, and a new warning stops again.
    cli.main(["submit", *seat, "A BUL S F GRE", "F GRE - ION"])
    capsys.readouterr()
    assert "TURKEY" not in m.readied()
    assert "support does nothing" in wait() and "TURKEY" not in m.readied()


def test_a_wait_during_a_submit_never_readies_the_new_orders(games, monkeypatch):
    m = Match.create("race", deadline_s=0)
    seat = ["--seat", token(m, "FRANCE")]
    cli.main(["submit", *seat, "A PAR H"])
    waits, write = [], gamemod._write

    def interrupted(path, text):        # `wait` starts halfway through `submit`
        if not waits and path.parent.name == "warned":
            waits.append(threading.Thread(
                target=cli.main, args=(["wait", *seat, "--timeout", "0s"],)))
            waits[0].start()
            waits[0].join(1)            # it can't finish: `submit` has the lock
        write(path, text)

    monkeypatch.setattr(gamemod, "_write", interrupted)
    cli.main(["submit", *seat, "A PAR - BRE"])              # into our own fleet: warned
    waits[0].join()
    assert "FRANCE" not in m.readied()                      # told, not yet confirmed
    cli.main(["wait", *seat, "--timeout", "0s"])
    assert "FRANCE" in m.readied()


def test_a_message_wakes_a_waiting_seat_and_takes_back_its_done(games, capsys):
    m = Match.create("mail", press="full")
    fr, en = (["--seat", token(m, p)] for p in ("FRANCE", "ENGLAND"))
    wait = lambda *a: (cli.main(["wait", *fr, "--timeout", "0s", "--poll", "0", *a]),
                       capsys.readouterr().out)[1]
    cli.main(["submit", *fr, "A PAR H"])
    capsys.readouterr()
    left = "AUSTRIA, ENGLAND, GERMANY, ITALY, RUSSIA, TURKEY"
    assert f"Still waiting on {left}." in wait() and "FRANCE" in m.readied()
    m.send("ITALY", ["RUSSIA"], "not for France")
    assert "FRANCE" in m.readied()
    cli.main(["send", *en, "--to", "FRANCE", "Channel DMZ?"])
    assert "FRANCE" not in m.readied()                      # before it could be final
    capsys.readouterr()
    told = wait("--draw")
    assert "ENGLAND → you: Channel DMZ?" in told and "until you run `wait --draw` again" in told
    assert "FRANCE" not in m.readied()
    told = wait("--draw")
    assert "Channel" not in told and "Draw votes this phase: 1 of 7, including yours" in told
    assert "FRANCE" in m.readied()
    m.send("ENGLAND", ["FRANCE"], "Wait, no draw")          # the vote goes too
    assert not m.draw_votes(m.load())[0]
    m.send("ITALY", ["FRANCE"], "\u2028 odd line break")
    cli.main(["inbox", *fr, "--last", "1"])                 # never skips an unread one
    both = capsys.readouterr().out
    assert "Wait, no draw" in both and "odd line" in both and "DMZ" not in both
    cli.main(["inbox", *fr])
    assert "No new messages" in capsys.readouterr().out
    cli.main(["inbox", *fr, "--last", "5"])
    assert "Channel DMZ?" in capsys.readouterr().out


def test_wait_never_says_done_when_the_seat_is_not(games, monkeypatch, capsys):
    m = Match.create("notdone", press="full")
    seat = ["--seat", token(m, "FRANCE")]
    cli.main(["submit", *seat, "A PAR H"])

    def during(act):
        """What `wait --draw` says if `act` happens while it waits."""
        acts = [act]
        monkeypatch.setattr(cli.time, "sleep", lambda s: acts and acts.pop()())
        capsys.readouterr()
        cli.main(["wait", *seat, "--draw", "--timeout", "1h"])
        return capsys.readouterr().out

    def read_elsewhere():
        m.send("ENGLAND", ["FRANCE"], "hello")
        cli.main(["inbox", *seat])

    for act in (read_elsewhere, lambda: cli.main(["submit", *seat, "A PAR - BUR"]),
                lambda: cli.main(["submit", *seat, "A PAR - LON"])):     # refused
        assert "have no draw vote in, until you run `wait --draw` again" in during(act)
        assert "FRANCE" not in m.readied() and not m.draw_votes(m.load())[0]

    def replaced():
        m.waiting("FRANCE", "newer")
        m.send("ENGLAND", ["FRANCE"], "for the newer one")
    assert "newer `wait`" in during(replaced) and len(m.unread("FRANCE")) == 1

    def replaced_by_one_that_shows_a_new_board():
        m.advance(force=True)
        cli.main(["wait", *seat])
        m.send("ENGLAND", ["FRANCE"], "for the next one")
    cli.main(["inbox", *seat])
    cli.main(["submit", *seat, "A PAR H"])
    during(replaced_by_one_that_shows_a_new_board)
    assert len(m.unread("FRANCE")) == 1


def test_orders_are_for_the_board_that_was_shown(games, monkeypatch, capsys):
    m = Match.create("shown")
    seat = ["--seat", token(m, "FRANCE")]
    render = board.render

    def resolves_just_after(*a, **kw):
        text = render(*a, **kw)
        m.advance(force=True)
        return text
    monkeypatch.setattr(board, "render", resolves_just_after)
    cli.main(["board", *seat])
    assert "S1901M" in capsys.readouterr().out and m.phase() == "F1901M"
    assert cli.main(["submit", *seat, "A PAR - BUR"]) == 1 and not m.submitted()


def test_only_the_living_count_and_a_dislodged_unit_lives(games):
    m = Match.create("living", press="full")
    g = position(m, "S1902M", {"GERMANY": ["A BEL"], "FRANCE": ["A BUR", "A PIC"], "ITALY": ["A ROM"]},
                 {**dict.fromkeys(m.powers, []), "FRANCE": ["PAR"], "ITALY": ["ROM"]})
    g.set_orders("FRANCE", ["A BUR - BEL", "A PIC S A BUR - BEL"])
    g.process()
    m.save(g)
    assert m.phase() == "S1902R"
    m.confirm("FRANCE", m.phase(), draw=True)
    m.confirm("ITALY", m.phase(), draw=True)
    assert not m.ended() and "eliminated" not in board.render(m, "GERMANY")
    assert m.send("GERMANY", ["ALL"], "still here")
    m.confirm("FRANCE", m.phase())
    assert not m.send("TURKEY", ["ALL"], "from the grave") and not m.unread("ITALY")[1:]


def test_supports_for_cross_power_convoys_are_told_apart(games):
    m = Match.create("x")
    units = {"ENGLAND": ["F LON", "F NTH"], "GERMANY": ["A HOL", "A KIE"]}
    g = position(m, "S1902M", units)
    cross = lambda g, p, loc: gamemod.cross_power_convoys(g, gamemod.legal_orders(g, p)[loc])
    assert cross(g, "ENGLAND", "LON") == {"F LON S A HOL - YOR"}        # only England could carry it
    assert "A HOL - YOR VIA" in cross(g, "GERMANY", "HOL")
    assert "A KIE S A HOL - BEL" not in cross(g, "GERMANY", "KIE")      # it can walk
    g = position(m, "S1902M", {"ENGLAND": ["F LON"], "GERMANY": ["A HOL", "F NTH"]})
    assert not cross(g, "ENGLAND", "LON")                               # Germany carries its own
    g = position(m, "S1902M", units)
    assert m.submit("ENGLAND", ["F LON S A HOL - YOR"]).ok              # still legal
    listed = gamemod.check_orders(g, "ENGLAND", ["F LON - PAR"]).errors[0]
    assert listed.endswith("F LON S A HOL - YOR")                       # and listed last


def test_board_lists_supports_for_other_powers_and_for_holds(games):
    g = position(Match.create("f"), "S1902M",
                 {"ENGLAND": ["F LON", "F NTH"], "GERMANY": ["A HOL"]})
    text = board._orders_section(g, "ENGLAND")
    assert "# F LON S: if convoyed by a fleet not its own, GERMANY A HOL - YOR" in text
    assert "# F NTH S: GERMANY A HOL, A HOL - BEL" in text
    assert "# F NTH C: GERMANY A HOL - BEL|DEN" in text
    assert "\nF LON H\n    F NTH S F LON\n" in text
    # Everything named that way is accepted in the form the board gives.
    for o in ("F NTH S A HOL", "F NTH S A HOL - BEL", "F LON S A HOL - YOR"):
        assert not gamemod.check_orders(g, "ENGLAND", [o]).errors, o


def test_board_shows_every_legal_order(games):
    """In full or in short, whoever's unit or fleet it involves."""
    g = position(Match.create("e"), "F1902M",
                 {"ENGLAND": ["F ENG", "A LON", "F NTH", "F NWY"], "FRANCE": ["A BEL", "A PIC", "F MAO"],
                  "GERMANY": ["A HOL", "F DEN"], "RUSSIA": ["A MOS", "F BOT"],
                  "ITALY": ["F SPA/SC", "A MAR"]})
    for power in ("ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA"):
        shown = set()
        for line in board._orders_section(g, power).splitlines()[1:]:
            line = line.strip()
            if "VIA is also legal" in line:
                start, dests = line[2:].split(" - ")[0], line.split("to: ")[1]
                shown |= {f"{start} - {d} VIA" for d in dests.split(", ")}
            elif line.startswith("# "):
                start, rest = line[2:].split(": ", 1)
                for part in re.sub("if convoyed by a fleet not its own, |with another power's fleet too, ",
                                   "", rest).split("; "):
                    for form in part.split(" ", 1)[1].split(", "):
                        unit, _, dests = form.partition(" - ")
                        shown |= ({f"{start} {unit} - {d}" for d in dests.split("|")} if dests
                                  else {f"{start} {unit}"})
            elif line:
                shown.add(line.split("   #")[0])
        legal = {o for os in gamemod.legal_orders(g, power).values() for o in os}
        # A support may name a coast, but the form without it always counts.
        legal = {o[:-3] if " S " in o and " - " in o and o[-3] == "/" else o for o in legal}
        assert shown == legal, power


def test_agents_get_the_rules_once_in_the_brief(games, capsys):
    m = Match.create("t")
    seat = ["--seat", token(m, "FRANCE")]
    fixed = (board.SYNTAX, board.RULES, board.READING.strip())
    assert all(t in cli.brief(m, "FRANCE") for t in fixed)
    cli.main(["board", *seat])
    first = capsys.readouterr().out
    cli.main(["submit", *seat, "A PAR - BUR"])
    m.advance(force=True)
    capsys.readouterr()
    cli.main(["wait", *seat])
    later = capsys.readouterr().out
    assert not any(t in first + later for t in fixed)
    assert "\nA PAR - BUR   #" in first and "\nA BUR - MUN   #" in later    # the orders stay
    assert all(t in board.render(m, "FRANCE") for t in fixed)            # model seats
