"""The local gunboat player and its seeded opponents."""
from random import Random

from diplomacy import Game

from vibe.game import Match, check_orders
from vibe.run import Runner, parse_seat
from vibe.smart import smart_orders


def test_back_an_attack_instead_of_bouncing():
    game = Game()
    game.clear_units()
    game.set_units("FRANCE", ["A PIC", "A BUR"])
    game.set_units("GERMANY", ["A BEL"])
    game.set_centers("FRANCE", ["MUN"])
    orders = smart_orders(game, "FRANCE", Random(0))
    assert check_orders(game, "FRANCE", orders).ok
    game.set_orders("FRANCE", orders)
    game.process()
    assert "A BEL" in game.get_units("FRANCE")
    retreat = smart_orders(game, "GERMANY", Random(1))
    assert len(retreat) == 1 and check_orders(game, "GERMANY", retreat).ok


def test_seed_replays_mixed_seats_through_winter(tmp_path):
    def season(name):
        match = Match.create(name, root=tmp_path, max_year=1901)
        seats = {p: parse_seat("fake" if p == "ITALY" else "smart", "", "")
                 for p in match.powers}
        runner = Runner(match, seats, seed=85, log=lambda *_: None)
        runner.play()
        assert match.ended() == "year cap 1901"
        assert match.history("W1901A")["orders"]["AUSTRIA"]
        return {path.stem: match.history(path.stem)["orders"]
                for path in (match.path / "history").glob("*.json")}

    assert season("first") == season("repeat")


def test_fleet_support_preserves_coast():
    game = Game()
    game.clear_units()
    game.set_units("FRANCE", ["F SPA/SC", "A GAS"])
    game.set_units("ITALY", ["A MAR"])
    game.clear_centers()
    game.set_centers("FRANCE", ["POR", "PAR", "BRE"])
    game.set_centers("ITALY", ["MAR"])
    orders = smart_orders(game, "FRANCE", Random(0))
    assert "F SPA/SC S A GAS - MAR" in orders
    assert check_orders(game, "FRANCE", orders).ok
