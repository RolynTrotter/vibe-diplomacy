"""The board as one power sees it, in plain text.

Everything here is either public (positions, centre counts, last phase's
orders) or belongs to `power` (its legal moves, its inbox). It is the whole of
what a seat needs to play a phase, so a seat never has to look anywhere else.
All geometry comes from the engine, so none of it can drift from the rules.
"""
from __future__ import annotations

import re

from diplomacy import Game

from vibe.game import ALL, POWERS, Match, alone, cross_power_convoys, own_convoys

SYNTAX = (
    "Order forms: move `A <from> - <to>` · hold `A <at> H` · support a move "
    "`A <at> S A <from> - <to>` · support a hold `A <at> S F <at>` · convoy "
    "`F <sea> C A <from> - <to>` with `A <from> - <to> VIA` · retreat "
    "`A <at> R <to>` · disband `A <at> D` · build `A <at> B` or `F <at> B`. "
    "Use F for fleets. Text after # is ignored. Units you don't order hold."
)

READING = (
    "Each line in the list of orders is a complete legal order. After # is what is in the "
    "destination. Indented under an order are the supports your other units "
    "could give it. Lines that start with # are more legal orders in short "
    "form: `# F NTH S: GERMANY A HOL, A HOL - BEL|KIE` means F NTH S A HOL, "
    "F NTH S A HOL - BEL or F NTH S A HOL - KIE. "
)

RULES = (
    "- Supply centres change hands only when a unit is in them after a Fall "
    "turn, including one that retreated there. A centre you leave empty in Spring is still yours unless another "
    "power's unit is standing in it when Fall ends. Each winter you build or "
    "disband to match your centre count.\n"
    "- A support only counts if the supported unit makes exactly that move. "
    "It is cut, and the supporter just holds, if the supporter is attacked "
    "from any province other than the one it is supporting into."
)


CARRY_SHOWN = 4000              # the newest few games' worth


def _base(prov: str) -> str:
    return prov.upper().split("/")[0]


def _no_coast(order: str) -> str:
    """A support names the destination without its coast: S F BLA - BUL."""
    return re.sub(r"/[A-Z]{2}\b", "", order)


def _units_by_prov(game: Game) -> dict[str, tuple[str, str]]:
    return {_base(u.split()[1]): (name, u)
            for name, p in game.powers.items() for u in p.units}


def _standings(game: Game, power: str) -> str:
    """Every supply centre by owner, biggest first, with any foreign unit on it."""
    occupied = _units_by_prov(game)

    def names(centres, owner) -> str:
        out = []
        for c in sorted(centres):
            hit = occupied.get(c)
            out.append(f"{c} ({hit[0]} {hit[1].split()[0]} there)"
                       if hit and hit[0] != owner else c)
        return ", ".join(out) or "none"

    rows = sorted(game.powers, key=lambda p: -len(game.powers[p].centers))
    lines = [f"- {p}: {len(game.powers[p].centers)} centres, {len(game.powers[p].units)} "
             f"units{' ← you' if p == power else ''} — {names(game.powers[p].centers, p)}"
             for p in rows]
    owned = {c for p in game.powers for c in game.powers[p].centers}
    neutral = [c for c in game.map.scs if c not in owned]
    if neutral:
        lines.append(f"- neutral: {len(neutral)} — {names(neutral, None)}")
    return "\n".join(lines)


def _last_phase(match: Match, game: Game) -> str:
    """The last movement phase in full, then any retreats or builds since.

    After a winter the builds alone say little; the moves before them are
    the only sign of what anyone intends.
    """
    phases = [str(k) for k in game.order_history.keys()]
    if not phases:
        return "_(nothing yet — this is the opening.)_"
    moves = [i for i, ph in enumerate(phases) if ph.endswith("M")]
    start = moves[-1] if moves else len(phases) - 1
    lines = []
    for ph in phases[start:]:
        hist = match.history(ph) or {}
        orders = sorted((p, o) for p, o in (hist.get("orders") or {}).items() if o)
        if ph == phases[start]:
            lines.append(f"_{ph}:_")
            lines += [f"- {p}: {', '.join(o)}" for p, o in orders]
            results = hist.get("results") or {}
            if results:
                lines.append("Results: " + "; ".join(f"{u} {', '.join(r)}"
                                                      for u, r in sorted(results.items())))
        elif orders:
            lines.append(f"_Then {ph}:_ " + "; ".join(f"{p} {', '.join(o)}" for p, o in orders))
    return "\n".join(lines)


_WHY = {
    "void": "VOID — the unit it supported or convoyed did not make that move",
    "no convoy": "NO CONVOY — no fleet carried it",
    "cut": "support CUT — the supporting unit was attacked",
    "bounce": "bounced — met equal or greater strength",
    "dislodged": "your unit was DISLODGED",
    "disrupted": "convoy disrupted",
}


def _my_outcomes(match: Match, game: Game, power: str) -> str:
    """What happened to your orders in your last movement phase, and why."""
    for phase in reversed([str(k) for k in game.order_history.keys()]):
        if not phase.endswith("M"):
            continue
        hist = match.history(phase) or {}
        mine = (hist.get("orders") or {}).get(power) or []
        if not mine:
            continue
        results = hist.get("results") or {}
        bad = []
        for o in mine:
            unit = " ".join(o.split()[:2])
            tags = results.get(unit) or []
            if tags:
                bad.append(f"- {o} → " + "; ".join(_WHY.get(t, t) for t in tags))
        refused = (hist.get("refused") or {}).get(power) or []
        out = (f"All {len(mine)} of your {phase} orders succeeded." if not bad else
               f"_{phase}:_ {len(mine) - len(bad)} succeeded, these did not:\n"
               + "\n".join(bad))
        if refused:
            out += ("\nYou also wrote these, which could not be used, so the orders "
                    "above were played instead:\n" + "\n".join(f"- {r}" for r in refused))
        return out
    return ""


def _digest(game: Game) -> str:
    """Centre changes, one line per year — the arc of the game."""
    snaps = [(str(ph), {p: set(c) for p, c in (st.get("centers") or {}).items()})
             for ph, st in game.state_history.items()]
    snaps.append((game.get_current_phase(),
                  {n: set(p.centers) for n, p in game.powers.items()}))
    years: dict[str, list[str]] = {}
    for (_, prev), (ph, cur) in zip(snaps, snaps[1:]):
        for name in sorted(cur):
            delta = ([f"+{c}" for c in sorted(cur[name] - prev.get(name, set()))]
                     + [f"−{c}" for c in sorted(prev.get(name, set()) - cur[name])])
            if delta:
                years.setdefault(ph[1:5], []).append(f"{name} {' '.join(delta)}")
    return "\n".join(f"- {y}: " + "; ".join(v) for y, v in sorted(years.items()))


SEASON = {
    "S": "Spring {y}: centres do not change hands this turn.",
    "F": "Fall {y}: when this turn ends, every supply centre goes to the power "
         "whose unit is standing in it.",
}


BY_CONVOY = " (convoy)"
BY_OTHERS = " (convoy, not by its own fleets)"
FAR = {"S": "if convoyed by a fleet not its own, ", "C": "with another power's fleet too, "}


def _season(game: Game) -> str:
    phase = game.get_current_phase()
    if game.phase_type == "M":
        return SEASON[phase[0]].format(y=phase[1:5])
    if game.phase_type == "R":
        return f"Retreats after {('Spring', 'Fall')[phase[0] == 'F']} {phase[1:5]}."
    return f"Winter {phase[1:5]}: builds and disbands."


def _reach(game: Game, power: str) -> str:
    """Each centre your units can move into: who owns it, what is on it, and
    who else can move in. Threats to your own centres are left out on purpose:
    listing them made seats camp at home (bench/RESULTS.md, fa-france-e1).

    Taken from the engine's own list of legal moves for every unit on the
    board, so it is exactly what can happen this turn. An army that could only
    come by convoy is marked; if the convoy would take another power's fleet,
    it is marked as that too, and a centre you could only reach that way is
    named in one line at the end.
    """
    if game.phase_type != "M":
        return ""
    possible = game.get_all_possible_orders()
    unit_at = {_base(u.split()[1]): (p, u) for p, pw in game.powers.items() for u in pw.units}
    # dest -> (power, unit) -> "" (moves there itself) or how it is convoyed
    can: dict[str, dict[tuple[str, str], str]] = {}
    solo: dict[str, set[str]] = {}
    for loc, opts in possible.items():
        who = unit_at.get(_base(loc))
        if not who:
            continue
        for o in opts:
            parts = o.split()
            if len(parts) >= 4 and parts[2] == "-" and " S " not in o and " C " not in o:
                ways = can.setdefault(_base(parts[3]), {})
                if not o.endswith(" VIA"):
                    ways[who] = ""
                elif who not in ways:
                    if who[0] not in solo:
                        solo[who[0]] = own_convoys(game, who[0])
                    ways[who] = BY_CONVOY if o in solo[who[0]] else BY_OTHERS
    owners = {c: p for p, pw in game.powers.items() for c in pw.centers}

    def line(c: str) -> str:
        owner = owners.get(c)
        whose = "yours" if owner == power else f"{owner}'s" if owner else "neutral"
        on = unit_at.get(c)
        there = (f"your {on[1]} on it" if on and on[0] == power else
                 f"{on[0]} {on[1]} on it" if on else "empty")
        ways = can.get(c, {})
        mine = [u + how for (p, u), how in ways.items() if p == power]
        others = [f"{p} {u}{how}" for (p, u), how in ways.items() if p != power]
        parts = [f"- {c} ({whose}, {there})"]
        if mine:
            parts.append(f"your {', '.join(mine)} can move in")
        parts.append(f"{', '.join(others)} can move in" if others else "no other power can move in")
        return " — ".join(parts)

    hows = {c: [how for (p, _), how in can.get(c, {}).items() if p == power]
            for c in game.map.scs if owners.get(c) != power}
    near = sorted(c for c, h in hows.items() if any(x != BY_OTHERS for x in h))
    far = sorted(c for c, h in hows.items() if h and c not in near)
    out = []
    if near:
        out += ["Centres your units can move into:"] + [line(c) for c in near]
    if far:
        out.append(f"Only by a convoy that needs another power's fleet: {', '.join(far)}")
    return "\n".join(out)


def _orders_section(game: Game, power: str, teach: bool = True) -> str:
    """Every move each unit can make, written as the order itself, one per line.

    One order per line, in the exact syntax, because a model will copy a line
    from here into its answer; anything that is not itself an order (arrows,
    lists, annotations outside a # comment) comes back as an illegal order.
    """
    # A support that names a coast (S F MAO - SPA/SC) is void if the fleet uses
    # the other one. The engine always offers it without the coast too, which
    # counts either way, so only that form is shown.
    possible = {loc: [o for o in opts if " S " not in o or " - " not in o or _no_coast(
                    o.rsplit(" - ", 1)[1]) == o.rsplit(" - ", 1)[1]]
                for loc, opts in game.get_all_possible_orders().items()}
    locs = game.get_orderable_locations(power)
    if not locs:
        due = len(game.powers[power].centers) - len(game.powers[power].units)
        if game.phase_type == "A" and due > 0:
            return (f"You have {due} more centre{'s' * (due > 1)} than units, but cannot build: "
                    "no home centre is both yours and empty. Just wait.")
        return "You have nothing to order this phase — just wait."
    occupied = _units_by_prov(game)
    owners = {c: p for p, pw in game.powers.items() for c in pw.centers}

    def note(order: str) -> str:
        """`# TURKEY centre, TURKEY A there`: what is in the destination."""
        if " - " not in order:
            return order
        dest = _base(order.split(" - ")[1].replace(" VIA", ""))
        what = []
        if dest in game.map.scs:
            owner = owners.get(dest)
            what.append("your centre" if owner == power else
                        f"{owner} centre" if owner else "neutral centre")
        hit = occupied.get(dest)
        what.append(f"{'your' if hit[0] == power else hit[0]} {hit[1].split()[0]} there"
                    if hit else "empty")
        return f"{order}   # {', '.join(what)}"

    lines = []
    if game.phase_type == "M":
        # Supports a unit could give each of your own moves, nested under the
        # move: "A BUD S A SER - BUL" goes under "A SER - BUL".
        backing: dict[str, list[str]] = {}
        for loc in locs:
            for o in possible.get(loc) or []:
                if " S " in o:
                    to = o.split(" S ", 1)[1]
                    backing.setdefault(_no_coast(to if " - " in to else f"{to} H"), []).append(o)
        solo = (own_convoys(game, power)
                if any(o.endswith(" VIA") for loc in locs for o in possible.get(loc) or [])
                else set())
        shown = {_no_coast(o) for loc in locs for o in possible.get(loc) or []
                 if " S " not in o and " C " not in o
                 and (not o.endswith(" VIA") or o in solo)}
        listed = {b for to, bs in backing.items() if to in shown for b in bs}
        for loc in locs:
            opts = possible.get(loc) or []
            moves = sorted(o for o in opts if (" - " in o and " S " not in o
                                               and " C " not in o) or o.endswith(" H"))
            others = [o for o in moves if o.endswith(" VIA") and o not in solo]
            for o in moves:
                if o in others:
                    continue
                lines.append(note(o))
                lines += [f"    {b}" for b in sorted(backing.get(_no_coast(o), []))]
            if others:
                # Legal, but many and rarely useful: one comment line, so it
                # costs little and can't be copied as an order by mistake.
                start = others[0].split(" - ")[0]
                dests = ", ".join(o.split(" - ")[1].replace(" VIA", "") for o in others)
                lines.append(f"# {start} - <to> VIA is also legal, with another power's "
                             f"fleet convoying, to: {dests}")
            lines += _in_short(game, power, opts, listed)
            lines.append("")
        return ((READING if teach else "") + "Pick one order per unit:\n"
                + "\n".join(lines).rstrip())

    for loc in locs:
        lines += sorted(possible.get(loc) or []) + [""]
    if game.phase_type == "R":
        return ("Your dislodged units must retreat or disband. Each line is a "
                "complete order; pick one per unit:\n" + "\n".join(lines).rstrip())
    n = len(game.powers[power].centers) - len(game.powers[power].units)
    what = f"build up to {n}" if n > 0 else f"disband {-n}"
    return (f"Adjustments: you {what}. Each line is a complete order:\n"
            + "\n".join(lines).rstrip()
            + ("\nSubmit nothing to waive builds." if n > 0 else ""))


def _in_short(game: Game, power: str, opts: list[str], listed: set[str]) -> list[str]:
    """A unit's legal supports and convoys that aren't `listed` in full.

    One comment line each: `# F NTH S: GERMANY A HOL, A HOL - BEL|KIE`.
    Supports for other powers matter most here. In gunboat they are one of the
    few ways to say anything, so the board has to show that they exist, but
    there are too many to give each its own line.
    """
    owner = {u: p for p, pw in game.powers.items() for u in pw.units}
    cross = cross_power_convoys(game, opts)
    out = []
    for kind in ("S", "C"):
        near, far = [], []
        for group, wanted in ((near, False), (far, True)):
            by: dict[str, dict[str, list[str]]] = {}
            for o in opts:
                parts = o.split()
                if parts[2] == kind and o not in listed and (o in cross) == wanted:
                    unit = " ".join(parts[3:5])
                    by.setdefault(owner.get(unit, power), {}).setdefault(unit, []).append(
                        parts[6] if len(parts) > 6 else "")
            for p, units in sorted(by.items()):
                forms = []
                for unit, dests in sorted(units.items()):
                    to = "|".join(sorted(d for d in dests if d))
                    forms += [unit] * ("" in dests) + [f"{unit} - {to}"] * bool(to)
                group.append(f"{'your' if p == power else p} {', '.join(forms)}")
        if far:
            near.append(FAR[kind] + "; ".join(far))
        if near:
            out.append(f"# {' '.join(opts[0].split()[:2])} {kind}: {'; '.join(near)}")
    return out


def warnings(game: Game, power: str, orders: list[str]) -> list[str]:
    """Where a legal set of orders works against itself. Facts, not advice.

    Only what is certain whatever anyone else does, so an army ordered to go
    by convoy counts as gone: an ally may be carrying it. Two units sent to
    one province is left alone, because a deliberate self-bounce is a sound
    way to hold it.
    """
    if game.phase_type != "M":
        return []
    mine = {_base(u.split()[1]): u for u in game.powers[power].units}
    does = {loc: f"{u} H" for loc, u in mine.items()}       # no order = hold
    does.update({_base(o.split()[1]): o for o in orders})
    goes = {loc: _base(o.split()[3]) if o.split()[2] == "-" else None for loc, o in does.items()}
    solo = alone(game, power)
    solo.set_orders(power, orders)
    solo.process()
    results = {u: [str(r) for r in rs]
               for u, rs in solo.get_phase_history()[-1].results.items()}

    out = []
    for order in orders:
        parts = order.split()
        tags = results.get(" ".join(parts[:2]), [])
        if parts[2] in ("S", "C"):
            helped = _base(parts[4])
            dest = _base(parts[6]) if len(parts) > 6 else None
            if helped not in mine:
                if parts[2] == "S" and dest in mine and goes[dest] is None:
                    out.append(f"{order}: but your own {mine[dest]} is staying there, and you "
                               "cannot help dislodge your own unit.")
            elif goes[helped] != dest or (      # or another coast, where the engine minds
                    dest and "/" in parts[6] and parts[6] != does[helped].split()[3]
                    and "void" in tags):
                out.append(f"{order}: but your {mine[helped]} is ordered {does[helped]}, so "
                           f"this {'support' if parts[2] == 'S' else 'convoy'} does nothing.")
        elif parts[2] == "-":
            at, dest = _base(parts[1]), _base(parts[3])
            if "no convoy" in tags:
                out.append(f"{order}: but the fleets you have ordered don't complete the convoy, "
                           "so it fails unless another power's fleet does.")
            if dest in mine and goes[dest] is None:
                out.append(f"{order}: but your own {mine[dest]} is staying there "
                           f"({does[dest]}), so this fails.")
            elif (dest in mine and goes[dest] == at and "VIA" not in order + does[dest]
                  and "bounce" in tags):        # it doesn't, if your own fleet carries one
                out.append(f"{order}: but your own {mine[dest]} is ordered the other way "
                           f"({does[dest]}), so this fails.")

    return out


def build_note(game: Game, power: str, orders: list[str]) -> str:
    """Said once, on `submit`, if no home centre may be free to build in.

    A question, not a mistake: builds may not come, so it never holds up `wait`."""
    if game.phase_type != "M" or not game.get_current_phase().startswith("F"):
        return ""
    me = game.powers[power]
    goes = {_base(u.split()[1]): _base(u.split()[1]) for u in me.units}
    goes.update({_base(o.split()[1]): _base(o.split()[3]) for o in orders if o.split()[2] == "-"})
    homes, ends = {c for c in me.homes if c in me.centers}, set(goes.values())
    if not homes or not homes <= ends or (
            len(set(me.centers) | ends & set(game.map.scs)) <= len(me.units)):
        return ""
    return (f"All your home centres will be occupied ({', '.join(sorted(homes))}) if these "
            "orders succeed. Do you plan to build in Winter? A new unit needs an empty "
            "home centre.")


def _inbox(match: Match, power: str, limit: int = 40) -> str:
    return letters(match.inbox(power)[-limit:], power) or "_(no messages yet)_"


def letters(msgs: list[dict], power: str) -> str:
    lines = []
    for m in msgs:
        if m["sender"] == power:
            lines.append(f"- [{m['phase']}] you → {', '.join(m['to'])}: {m['body']}")
        else:
            to = "everyone" if ALL in m["to"] else (
                "you" if m["to"] == [power] else ", ".join(m["to"]))
            lines.append(f"- [{m['phase']}] {m['sender']} → {to}: {m['body']}")
    return "\n".join(lines)


def draw_line(match: Match, game: Game, power: str) -> str:
    """How many have voted for a draw, never who."""
    votes, alive = match.draw_votes(game)
    return (f"Draw votes this phase: {len(votes)} of {len(alive)}"
            + (", including yours" if power in votes else "") if votes else "")


def render(match: Match, power: str, *, inbox: bool = False,
           picture: str | None = None, teach: bool = True, game: Game | None = None) -> str:
    """The board for `power` this phase, as markdown.

    `teach` adds what never changes: the rules, the order forms and how to
    read the list of orders. Model seats start from nothing on every call, so
    they need it each time; an agent seat has it once, in its brief.
    """
    game = game or match.load()
    phase = game.get_current_phase()
    me = game.powers[power]
    press = "full press" if match.full_press else "gunboat (no messages)"
    out = [f"# {power} — {phase} — {match.name}, {press}"]
    if match.ended():
        out += ["", f"**GAME OVER — {match.ended()}.**", "", "## Final supply centres",
                _standings(game, power)]
        return "\n".join(out)
    if not match.alive(game, power):
        out += ["", "You have been eliminated. Nothing more to do.",
                "", "## Last moves", _last_phase(match, game)]
        return "\n".join(out)

    sub = match.submitted(game)
    ready = match.readied(game)
    owing = match.owing(game)
    out += [
        _season(game),
        f"Submitted this phase: {len([p for p in sub if p in owing])}/{len(owing)}"
        + (" (including you)" if power in sub else "")
        + f"; done: {len([p for p in ready if p in owing])}/{len(owing)}",
        *([line] if (line := draw_line(match, game, power)) else []),
        "", "## You",
        f"- Units: {', '.join(me.units) or 'none'}",
        *([f"- Dislodged, to retreat or disband: {', '.join(sorted(me.retreats))}"]
          if me.retreats else []),
        f"- Centres ({len(me.centers)}): {', '.join(sorted(me.centers)) or 'none'}",
    ]
    if notes := match.notes(power).strip():
        out += ["", "## Your notebook (only you see this)", notes]
    if match.carry_over and not game.order_history and (
            carried := match.carried(power).strip()):
        out += ["", f"## Notes from earlier players of {power}", carried[-CARRY_SHOWN:]]
    out += [
    ]
    if reach := _reach(game, power):
        out += ["", "## Centres you can move into this turn", reach]
    out += [
        "", "## Your orders this phase", _orders_section(game, power, teach),
        *(["", SYNTAX] if teach else []),
        "", f"## Supply centres ({len(game.map.scs)}; 18 wins)", _standings(game, power),
    ]
    out += ["", "## Everyone's units"] + [
        f"- {p}: {', '.join(game.powers[p].units) or 'none'}"
        + (f" (dislodged: {', '.join(sorted(game.powers[p].retreats))})"
           if game.powers[p].retreats else "") for p in sorted(game.powers)]
    out += ["", "## Last moves", _last_phase(match, game)]
    mine = _my_outcomes(match, game, power)
    if mine:
        out += ["", "## How your last orders went", mine]
    digest = _digest(game)
    if digest:
        out += ["", "## Centre changes by year", digest]
    if inbox and match.full_press:
        out += ["", "## Messages", _inbox(match, power)]
    if picture:
        out += ["", f"A picture of the board is at {picture}"]
    if teach:
        out += ["", "## Rules", RULES]
    return "\n".join(out)
