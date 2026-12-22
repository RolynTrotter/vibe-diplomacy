"""Token-free gunboat player. Rank legal orders, breaking ties with the seat RNG.

Inspired by DumbBot's proximity and defence heuristics, with just one ring
of neighbours and no search or convoy planning:
https://github.com/diplomacy/research/blob/master/diplomacy_research/players/rulesets/dumbbot_ruleset.py
"""
from vibe.game import legal_orders


def smart_orders(game, power, rng):
    legal = legal_orders(game, power)
    player = game.powers[power]
    targets = set(game.map.scs) - set(player.centers)

    def proximity(loc):
        return len({p.upper()[:3] for p in game.map.abut_list(loc)} & targets)

    if game.phase_type == "A":
        n = len(player.centers) - len(player.units)
        suffix = " B" if n > 0 else " D"
        choices = []
        for loc, options in sorted(legal.items()):
            candidates = [o for o in options if o.endswith(suffix)]
            if candidates:
                order = rng.choice(candidates)
                choices.append((proximity(order.split()[1]), rng.random(), order))
        choices.sort(reverse=n > 0)
        return [o for _, _, o in choices[:abs(n)]]

    own = {u[2:5] for u in player.units}
    enemies = {u[2:5] for p, side in game.powers.items() if p != power for u in side.units}
    retreats = game.phase_type == "R"
    threatened = {loc for loc in player.centers
                  if any(p.upper()[:3] in enemies for p in game.map.abut_list(loc))}
    ranked = []
    for loc, options in sorted(legal.items()):
        for order in options:
            words = order.split()
            if words[2] == "H":
                # Stay on a prize through Fall, and guard exposed centres.
                score = 12 if loc in threatened or (game.get_current_phase()[0] == "F"
                                                    and loc in targets) else 0
                dest = loc
            elif words[2] in ("-", "R") and words[-1] != "VIA":
                dest = words[3][:3]
                if dest in own:
                    continue
                score = proximity(words[3])
                if dest in targets:
                    score += 7 if dest in enemies else 14
                elif dest in threatened:
                    score += 6
            else:
                continue
            ranked.append((score, rng.random(), loc, dest, order))

    # Reserve each destination once. Prefer backing a teammate's attack
    # on a centre to making a low-value staging move.
    chosen = {}
    taken = set()
    for score, _, loc, dest, order in sorted(ranked, reverse=True):
        if loc in chosen or dest in taken:
            continue
        if not retreats and score < 6:
            for move in chosen.values():
                words = move.split()
                if words[2] == "-" and words[3][:3] in targets:
                    support = f"{' '.join(order.split()[:2])} S {move}"
                    if support in legal[loc]:
                        order = support
                        dest = loc
                        break
        chosen[loc] = order
        taken.add(dest)
    if retreats:
        for loc, options in sorted(legal.items()):
            if loc not in chosen:
                chosen[loc] = next(o for o in options if o.endswith(" D"))
    return list(chosen.values())
