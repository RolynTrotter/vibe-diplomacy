"""T-0125: a power cannot support the dislodgement of its own unit.

Exercise the dependency directly. Keep the player warning and adjudication
separate: the same support can be useful if the defender moves away.
"""
import pytest
from diplomacy import Game


@pytest.mark.parametrize("defender, defence, attack", [
    ("AUSTRIA", ["F TRI H", "A BUD S A VEN - TRI"], ["A VEN - TRI", "F ADR H"]),
    ("AUSTRIA", ["F TRI H", "A BUD S A VEN - TRI"],
     ["A VEN - TRI VIA", "F ADR C A VEN - TRI"]),
    ("TURKEY", ["A BUL H", "A CON S A SMY - BUL"],
     ["A SMY - BUL VIA", "F AEG C A SMY - BUL"]),
])
def test_support_cannot_dislodge_own_unit(defender, defence, attack):
    game = Game()
    game.clear_units()
    victim, supporter, attacker = (order[:5] for order in (*defence, attack[0]))
    game.set_units(defender, [victim, supporter])
    game.set_units("ITALY", [attacker, attack[1][:5]])
    game.set_orders(defender, defence)
    game.set_orders("ITALY", attack)
    assert not game.error

    results = game.process().results
    assert victim in game.get_units(defender)
    assert attacker in game.get_units("ITALY")
    assert "bounce" in results[attacker]
    assert "void" in results[supporter]


def test_convoy_support_counts_when_defender_vacates():
    game = Game()
    game.clear_units()
    game.set_units("TURKEY", ["A BUL", "A CON"])
    game.set_units("ITALY", ["A SMY", "F AEG"])
    game.set_units("AUSTRIA", ["A SER"])
    game.set_orders("TURKEY", ["A BUL - RUM", "A CON S A SMY - BUL"])
    game.set_orders("ITALY", ["A SMY - BUL VIA", "F AEG C A SMY - BUL"])
    game.set_orders("AUSTRIA", ["A SER - BUL"])
    assert not game.error

    results = game.process().results
    assert "A RUM" in game.get_units("TURKEY")
    assert "A BUL" in game.get_units("ITALY")
    assert "bounce" in results["A SER"]
    assert not results["A CON"]
