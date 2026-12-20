"""A match on disk, and everything that changes it.

Each match is one directory, `games/<name>/` (gitignored):

    config.json          press, deadline, year cap, the seat tokens  (host only)
    game.json            the engine's saved-game format: every phase so far
    pending/<POWER>.json this phase's orders, until it resolves     (host only)
    ready/<POWER>        the phase a power has declared itself done with
    history/<phase>.json what was ordered and what happened, once resolved
    mail.jsonl           every message, revealed to the site when the game ends
    notes/<POWER>.md     a seat's private notebook, shown back to it on its board
    notes.jsonl          every notebook as written, by phase (for log.md)
    log.md               the readable record: press, orders, results, notes
    briefs/<POWER>.md    the one page a seat is handed

Carry-over notes (optional, off unless the match is created with them) outlive
a match: `_carry_over/<POWER>.md`, beside the matches, is what earlier players
of each power left for the next one.

Order secrecy is by not telling: a seat acts through its token, and nothing a
seat is shown names another seat's files. Submitting and being Ready are
separate: orders can be in while the talking goes on. A phase resolves the
moment every power that owes orders is Ready, or when its deadline passes
(missing orders hold) — whichever process notices first does the work, under a
file lock, so there is no daemon.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from diplomacy import Game
from diplomacy.utils.export import from_saved_game_format, to_saved_game_format

ROOT = Path(__file__).resolve().parent.parent
# Where matches live. VIBE_GAMES moves them, e.g. to an external drive through a
# stable path (~/Storage/fast/diplomacy/games). That directory is never created
# here, and it counts as present only while it holds the marker file below,
# placed once on the drive itself: an empty mount point, or a folder left on the
# boot disk, has no marker, so nothing is written to the wrong disk.
LOCAL_GAMES = ROOT / "games"
STORAGE_MARKER = ".vibe-storage"
EXTERNAL = bool(os.environ.get("VIBE_GAMES"))     # configured: the marker guard applies
GAMES = Path(os.environ["VIBE_GAMES"]).expanduser() if EXTERNAL else LOCAL_GAMES


def storage_ready(root: Path | None = None) -> bool:
    """Whether matches can be written: the local games/ is made on first use,
    a configured location must already be there."""
    root = Path(root or GAMES)
    if EXTERNAL:
        return (root / STORAGE_MARKER).is_file()
    root.mkdir(exist_ok=True)
    return True
POWERS = ("AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY")
# Maps from the engine. A match plays the powers its map has: the 1v1 variant
# leaves every other centre empty and unowned.
MAPS = {"standard": "Standard", "standard_france_austria": "France vs Austria"}
ALL = "ALL"
NOTES_MAX = 2000                # a notebook, not a diary: it is on every board
CARRY_MAX = 1500                # one game's carry-over entry


# --------------------------------------------------------------------------- #
# Orders: normalize and validate against the engine's own enumeration
# --------------------------------------------------------------------------- #
def normalize(order: str) -> str:
    """'a par-bur' -> 'A PAR - BUR', so any spacing/case compares equal."""
    text = order.split("#")[0].upper().strip().rstrip(".,;")
    # "F LON: F LON - NTH" / "F LON: H" — a unit written as a label
    label = re.match(r"^([AF]\s+[A-Z/]+)\s*:\s*(.*)$", text)
    if label:
        text = label[2] if re.match(r"^[AF]\s", label[2]) else f"{label[1]} {label[2]}"
    text = text.replace("→", "-").replace("->", "-")
    text = text.replace("-", " - ")
    return re.sub(r"\s+", " ", text)


def legal_orders(game: Game, power: str) -> dict[str, list[str]]:
    """Orderable province -> every legal order there, for `power` this phase."""
    possible = game.get_all_possible_orders()
    out: dict[str, list[str]] = {}
    for loc in game.get_orderable_locations(power):
        opts = possible.get(loc) or []
        if opts:
            out[loc.split("/")[0]] = sorted(opts)
    return out


def alone(game: Game, power: str) -> Game:
    """The same phase with only `power`'s units on the board."""
    solo = Game(map_name=game.map.name)
    solo.set_current_phase(game.get_current_phase())
    solo.clear_units()
    solo.set_units(power, list(game.powers[power].units))
    return solo


def own_convoys(game: Game, power: str) -> set[str]:
    """Every `VIA` move, of anyone's army, that `power`'s fleets can carry alone.

    The engine lists a convoy through anyone's fleets, so ask it again with
    only this power's fleets on the board: what is left needs nobody else.
    """
    solo = alone(game, power)
    for p, pw in game.powers.items():
        if p != power:
            solo.set_units(p, [u for u in pw.units if u.startswith("A")])
    return {o for opts in solo.get_all_possible_orders().values()
            for o in opts if o.endswith(" VIA")}


def cross_power_convoys(game: Game, orders: list[str]) -> set[str]:
    """Those of `orders` that only work if an army is convoyed by a fleet that
    isn't its own power's: such a move, or a support for one. Also a convoy
    that the fleet's own power can't complete alone.

    England's `F LON S A HOL - YOR` is one when the army is German and the only
    fleet that could carry it is English. All are legal, and rarely wanted, so
    lists of orders put them last. A support's target is named without its
    coast, as the engine does.
    """
    if game.phase_type != "M":
        return set()
    owner = {u: p for p, pw in game.powers.items() for u in pw.units}
    bare = lambda o: re.sub(r"/[A-Z]{2}\b", "", o)
    own: dict[str, set[str]] = {}
    walks = {bare(o) for opts in game.get_all_possible_orders().values() for o in opts
             if o.split()[2:3] == ["-"] and not o.endswith(" VIA")}
    out = set()
    for order in orders:
        move = re.split(" [SC] ", order, maxsplit=1)[-1]
        if not move.startswith("A ") or " - " not in move:
            continue
        if not order.endswith(" VIA") and " C " not in order and bare(move) in walks:
            continue
        carrier = order if " C " in order else move
        power = owner.get(" ".join(carrier.split()[:2]))
        if not power:
            continue
        if power not in own:
            own[power] = {bare(o) for o in own_convoys(game, power)}
        if bare(move.removesuffix(" VIA")) + " VIA" not in own[power]:
            out.add(order)
    return out


@dataclass
class Checked:
    accepted: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)   # short, for the seat's next board

    @property
    def ok(self) -> bool:
        return not self.errors


def check_orders(game: Game, power: str, orders: list[str]) -> Checked:
    """Accepted canonical orders, and one readable error per rejected one.

    One order per unit. A unit given two different orders is not guessed at
    (a model that pastes the whole list of legal moves names every one of
    them): it holds, and the error says so. Repeating the same order is fine.
    """
    legal = legal_orders(game, power)
    canon = {normalize(o): o for opts in legal.values() for o in opts}
    out = Checked()
    per_unit: dict[str, list[str]] = {}
    for raw in orders:
        if not raw.strip():
            continue
        norm = normalize(raw)
        if norm in canon:
            order = canon[norm]
            parts = order.split()
            key = parts[1].split("/")[0] if parts[0] in ("A", "F") else order
            if order not in per_unit.setdefault(key, []):
                per_unit[key].append(order)
            continue
        parts = norm.split()
        loc = (parts[1] if len(parts) > 1 and parts[0] in ("A", "F")
               else parts[0]).split("/")[0]
        if loc in legal:
            far = cross_power_convoys(game, legal[loc])
            opts = sorted(legal[loc], key=lambda o: o in far)       # those last
            shown = opts if len(opts) <= 25 else opts[:25] + ["..."]
            out.errors.append(f"{raw!r} is not legal. Legal orders for {loc}: "
                              + ", ".join(shown))
            why = "not a legal order"
            if len(parts) == 4 and parts[2] == "-":
                dest = parts[3].split("/")[0]
                if not game.map.abuts(parts[0], parts[1], "-", parts[3]):
                    why += f": {loc} does not border {dest}"
            out.refused.append(f"{norm} — {why}")
        else:
            out.errors.append(f"{raw!r}: you have nothing to order at {loc} this "
                              f"phase. You can order: {', '.join(sorted(legal)) or 'nothing'}")
            out.refused.append(f"{norm} — you had nothing to order at {loc}")
    for loc, given in per_unit.items():
        # Two builds offered for one centre ("A BER B", "F BER B"): the last
        # one written is the choice. Any other unit with two orders holds.
        if len(given) == 1 or all(o.endswith(" B") for o in given):
            out.accepted.append(given[-1])
            continue
        shown = given if len(given) <= 4 else given[:4] + ["..."]
        out.errors.append(f"{len(given)} different orders for {loc} ({', '.join(shown)}); "
                          f"it holds. Give exactly one order per unit")
        out.refused.append(f"{len(given)} different orders for {loc} — it held")
    return out


# --------------------------------------------------------------------------- #
# The match
# --------------------------------------------------------------------------- #
class MatchError(Exception):
    pass


class LateOrders(MatchError):
    """Orders written for a phase that has already resolved."""


def _write(path: Path, text: str) -> None:
    """Replace a file in one step, so a reader never sees half of it.

    Several processes and threads read these files while one writes them
    (`status` while the runner plays, seats while a phase resolves).
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _said(path: Path) -> str:
    """What a marker file says; nothing if it isn't there, or has just gone."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def _year(phase: str) -> int:
    return int(phase[1:5]) if len(phase) >= 5 and phase[1:5].isdigit() else 0


class Match:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not (self.path / "config.json").exists():
            raise MatchError(f"no match at {self.path}")

    # -- creating and finding ------------------------------------------------ #
    @classmethod
    def create(cls, name: str, *, press: str = "none", max_year: int = 1910,
               deadline_s: int = 0, root: Path | None = None,
               map_name: str = "standard", carry_over: bool = False) -> "Match":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise MatchError("match names are letters, digits, - and _")
        path = Path(root or GAMES) / name
        if path.exists():
            raise MatchError(f"match {name!r} already exists at {path}")
        if map_name not in MAPS:
            raise MatchError(f"unknown map {map_name!r}; try {', '.join(MAPS)}")
        game = Game(map_name=map_name)
        powers = sorted(game.powers)
        if not storage_ready(path.parent):
            raise MatchError(f"match storage is not available at {path.parent} "
                             f"(is the drive mounted? it needs its {STORAGE_MARKER} file)")
        path.mkdir()
        config = {
            "name": name, "press": press, "max_year": max_year,
            "deadline_s": deadline_s, "phase_started": time.time(),
            "ended": None,
            "map": map_name, "powers": powers, "carry_over": carry_over,
            "seats": {p: secrets.token_hex(12) for p in powers},
        }
        _write(path / "config.json", json.dumps(config, indent=2))
        match = cls(path)
        game.note = name
        match.save(game)
        return match

    @classmethod
    def open(cls, name: str, root: Path | None = None) -> "Match":
        return cls(Path(root or GAMES) / name)

    @classmethod
    def by_token(cls, token: str, root: Path | None = None) -> tuple["Match", str]:
        """The match and power a seat token belongs to."""
        for cfg in sorted(Path(root or GAMES).glob("*/config.json")):
            seats = json.loads(cfg.read_text()).get("seats", {})
            for power, tok in seats.items():
                if tok == token:
                    return cls(cfg.parent), power
        raise MatchError(f"no seat with token {token!r}")

    @staticmethod
    def all(root: Path | None = None) -> list["Match"]:
        return [Match(c.parent) for c in sorted(Path(root or GAMES).glob("*/config.json"))]

    # -- state --------------------------------------------------------------- #
    @property
    def config(self) -> dict:
        return json.loads((self.path / "config.json").read_text())

    def _set_config(self, **changes) -> None:
        cfg = self.config
        cfg.update(changes)
        _write(self.path / "config.json", json.dumps(cfg, indent=2))

    @property
    def name(self) -> str:
        return self.config["name"]

    @property
    def powers(self) -> tuple[str, ...]:
        """The powers this match is played by (all seven, unless a variant)."""
        return tuple(self.config.get("powers") or POWERS)

    @property
    def full_press(self) -> bool:
        return self.config.get("press") == "full"

    def load(self) -> Game:
        return from_saved_game_format(json.loads((self.path / "game.json").read_text()))

    def save(self, game: Game) -> None:
        _write(self.path / "game.json", json.dumps(to_saved_game_format(game)))

    def phase(self) -> str:
        return self.load().get_current_phase()

    def ended(self) -> str | None:
        """Why the game is over ('solo FRANCE', 'year cap 1910'), or None."""
        return self.config.get("ended")

    @contextmanager
    def _lock(self):
        with open(self.path / ".lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    # -- orders -------------------------------------------------------------- #
    @staticmethod
    def owing(game: Game) -> list[str]:
        """Powers that have something to order this phase."""
        return [p for p in sorted(game.powers) if game.get_orderable_locations(p)]

    def _pending(self, power: str) -> Path:
        return self.path / "pending" / f"{power}.json"

    def submitted(self, game: Game | None = None) -> list[str]:
        game = game or self.load()
        phase = game.get_current_phase()
        out = []
        for p in self.powers:
            if json.loads(_said(self._pending(p)) or "{}").get("phase") == phase:
                out.append(p)
        return out

    def readied(self, game: Game | None = None) -> list[str]:
        """Powers that have declared themselves done with this phase."""
        phase = (game or self.load()).get_current_phase()
        d = self.path / "ready"
        return [p for p in self.powers if _said(d / p) == phase]

    @staticmethod
    def alive(game: Game, power: str) -> bool:
        """Still playing: a lone dislodged unit may yet retreat into a centre."""
        me = game.powers[power]
        return bool(me.units or me.centers or me.retreats)

    def look(self) -> tuple[Game, list[str]]:
        """The game and who is Ready, as they stood at one moment."""
        with self._lock():
            game = self.load()
            return game, self.readied(game)

    def set_ready(self, power: str, ready: bool = True, *, phase: str | None = None) -> bool:
        """Declare `power` done with the phase (or not). Ready resolves the
        phase once every power that owes orders is Ready. False if `phase`
        has already resolved."""
        if self.ended():
            raise MatchError(f"the game is over ({self.ended()})")
        with self._lock():
            current = self.load().get_current_phase()
            if phase and phase != current:
                return False
            f = self.path / "ready" / power
            if ready:
                f.parent.mkdir(exist_ok=True)
                _write(f, current)
            else:
                f.unlink(missing_ok=True)
        self.advance()
        return True

    def submit(self, power: str, orders: list[str], *, partial: bool = False,
               phase: str | None = None, refused: list[str] = (),
               ready: bool = False, warned: list[str] | None = None) -> Checked:
        """Check and store `power`'s orders, replacing any earlier set.

        Any error rejects the whole set unless `partial`, in which case the
        legal orders are kept and the rest hold. An empty list is a valid
        submission: everything holds (or, in winter, builds are waived).

        `phase` is the phase the orders were written for. If that phase has
        already resolved they are refused, never applied to the next one:
        spring orders are often still legal in the fall, and would be
        silently accepted there.

        `refused` adds orders the seat wrote earlier that could not be used,
        so its next board can say so; otherwise a corrected set reads as
        though nothing had gone wrong.

        Submitting does not resolve the phase; being Ready does. `ready`
        declares it in the same step, once the orders are stored. `warned`
        (even if empty) does the opposite: the seat is not Ready until it has
        run `confirm` on these orders, which first gives it those warnings.
        """
        if self.ended():
            raise MatchError(f"the game is over ({self.ended()})")
        with self._lock():
            game = self.load()
            current = game.get_current_phase()
            if phase and phase != current:
                raise LateOrders(f"{phase} has already resolved (it is now {current}); "
                                 f"these orders were not used")
            checked = check_orders(game, power, orders)
            if warned is not None:      # even if refused: it wants to change them
                (self.path / "ready" / power).unlink(missing_ok=True)
                (self.path / "draw" / power).unlink(missing_ok=True)
            if checked.ok or partial:
                if warned is not None:
                    self._set_warned(power, current, warned)
                f = self._pending(power)
                f.parent.mkdir(exist_ok=True)
                _write(f, json.dumps({"phase": game.get_current_phase(),
                                         "orders": checked.accepted,
                                         "refused": [*refused, *checked.refused]}))
                if ready:
                    (self.path / "ready").mkdir(exist_ok=True)
                    _write(self.path / "ready" / power, current)
        self.advance()
        return checked

    def advance(self, *, force: bool = False) -> dict | None:
        """Resolve the phase if everyone is Ready, its deadline passed, or forced.
        If every surviving power voted for a draw, end the game instead.

        Returns what resolved, or None if the phase is still open.
        """
        with self._lock():
            if self.ended():
                return None
            game = self.load()
            cfg = self.config
            votes, alive = self.draw_votes(game)
            if votes == alive:
                self._set_config(ended=f"draw between {', '.join(alive)}")
                self.write_log()
                return None
            owing = self.owing(game)
            done = set(self.readied(game))
            late = (cfg.get("deadline_s") and not self.runner_busy() and
                    time.time() - cfg["phase_started"] > cfg["deadline_s"])
            if not (force or late or done >= set(owing)):
                return None
            how = "forced" if force else "everyone ready" if done >= set(owing) else "deadline"
            return self._resolve(game, owing, how)

    def runner_busy(self) -> bool:
        """Whether `dip run` has calls in flight for this phase.

        The deadline is for players who have gone away, not for a model the
        runner is still waiting on, so it does not fire while this is true.
        """
        f = self.path / "busy"
        if not f.exists():
            return False
        try:
            os.kill(int(f.read_text().strip()), 0)
            return True
        except (ValueError, ProcessLookupError, PermissionError):
            return False

    def _resolve(self, game: Game, owing: list[str], how: str = "everyone ready") -> dict:
        phase = game.get_current_phase()
        missing = sorted(set(owing) - set(self.submitted(game)))
        refused = {}
        for power in owing:
            f = self._pending(power)
            if f.exists():
                data = json.loads(f.read_text())
                if data.get("phase") == phase:
                    game.set_orders(power, data["orders"], expand=True, replace=True)
                    if data.get("refused"):
                        refused[power] = data["refused"]
        ordered = {p: list(game.get_orders(p)) for p in self.powers}
        game.process()
        results = {}
        try:
            results = {u: [str(r) for r in res if str(r)]
                       for u, res in game.result_history.last_value().items()}
        except (AttributeError, IndexError, KeyError):
            pass
        summary = {"phase": phase, "orders": ordered,
                   "results": {u: r for u, r in results.items() if r},
                   "missing": missing, "resolved": how, "refused": refused}
        self.save(game)
        hist = self.path / "history"
        hist.mkdir(exist_ok=True)
        _write(hist / f"{phase}.json", json.dumps(summary, indent=2))
        for f in [*(self.path / "pending").glob("*.json"), *(self.path / "ready").glob("*")]:
            f.unlink()

        ended = None
        if game.is_game_done:
            leader = max(self.powers, key=lambda p: len(game.powers[p].centers))
            ended = f"solo {leader}" if len(game.powers[leader].centers) >= 18 else "draw"
        elif _year(game.get_current_phase()) > (self.config.get("max_year") or 9999):
            ended = f"year cap {self.config['max_year']}"
        self._set_config(phase_started=time.time(), ended=ended)
        self.write_log()
        return summary

    def history(self, phase: str) -> dict | None:
        f = self.path / "history" / f"{phase}.json"
        return json.loads(f.read_text()) if f.exists() else None

    def seen(self, power: str, phase: str | None = None) -> str | None:
        """The last phase shown to a seat; record a new one if given."""
        f = self.path / "seen" / power
        if phase:
            f.parent.mkdir(exist_ok=True)
            _write(f, phase)
            return phase
        return f.read_text().strip() if f.exists() else None

    def _set_warned(self, power: str, phase: str, warnings: list[str]) -> None:
        """Keep the warnings about `power`'s orders for its next `confirm`.

        The same warnings are kept once a phase, so a seat that repeats
        `submit` and `wait` as one command isn't stopped for ever.
        """
        f = self.path / "warned" / f"{power}.json"
        f.parent.mkdir(exist_ok=True)
        now = {"phase": phase, "warnings": sorted(warnings)}
        told = f.exists() and json.loads(f.read_text()) == {**now, "told": True}
        _write(f, json.dumps({**now, "told": told}))

    def confirm(self, power: str, phase: str, *, draw: bool = False) -> list[str]:
        """Declare `power` Ready, unless it has warnings it has not been told
        yet: then return those and leave it un-Ready. One step, so a `submit`
        running at the same time falls wholly before or after it.

        Nor is it Ready while it has messages it has not read.

        `draw` also votes to end the game now as a draw. The vote lasts until
        the phase resolves, the seat submits or confirms again without it, or
        a message reaches it."""
        f = self.path / "warned" / f"{power}.json"
        read = self.path / "read" / power
        with self._lock():
            if not read.exists():           # from now on `send` un-Readies it
                read.parent.mkdir(exist_ok=True)
                _write(read, "0")
            data = json.loads(f.read_text()) if f.exists() else {}
            if data.get("phase") == phase and data["warnings"] and not data["told"]:
                _write(f, json.dumps({**data, "told": True}))
                return data["warnings"]
            if self.unread(power):
                return []
            if not self.ended() and self.phase() == phase:
                (self.path / "ready").mkdir(exist_ok=True)
                _write(self.path / "ready" / power, phase)
                if draw:
                    (self.path / "draw").mkdir(exist_ok=True)
                    _write(self.path / "draw" / power, phase)
                else:
                    (self.path / "draw" / power).unlink(missing_ok=True)
        self.advance()
        return []

    def draw_votes(self, game: Game) -> tuple[list[str], list[str]]:
        """Who voted for a draw this phase, and every power that must."""
        alive = [p for p in self.powers if self.alive(game, p)]
        phase = game.get_current_phase()
        return [p for p in alive if _said(self.path / "draw" / p) == phase], alive

    def waiting(self, power: str, ticket: str = "") -> str:
        """The seat's newest `wait`; a new one given here replaces the last,
        so one left running in the background can't read its messages."""
        f = self.path / "waiting" / power
        if ticket:
            f.parent.mkdir(exist_ok=True)
            _write(f, ticket)
        return ticket or _said(f)

    # -- press --------------------------------------------------------------- #
    def send(self, sender: str, to: list[str], body: str) -> list[str]:
        """Record one message. Returns the recipients it went to: none if the
        game is over or the sender is out of it."""
        if not self.full_press:
            raise MatchError("this is a gunboat game: no messages")
        to = [t.upper() for t in to]
        bad = [t for t in to if t not in self.powers and t != ALL]
        if bad:
            raise MatchError(f"unknown recipient(s) {', '.join(bad)}; "
                             f"use power names or ALL")
        if ALL in to:
            to = [ALL]
        to = [t for t in to if t != sender]
        body = body.strip()
        if not body or not to:
            return []
        with self._lock(), open(self.path / "mail.jsonl", "a") as fh:
            game = self.load()
            if self.ended() or not self.alive(game, sender):
                return []
            entry = {"phase": game.get_current_phase(), "sender": sender, "to": to,
                     "body": body, "time": time.time()}
            fh.write(json.dumps(entry) + "\n")
            # An agent seat reads it before its orders or its vote for a draw
            # can be final. Model seats, which wait for nothing, have no file there.
            for p in self.powers:
                if p != sender and (p in to or ALL in to) and (self.path / "read" / p).exists():
                    (self.path / "ready" / p).unlink(missing_ok=True)
                    (self.path / "draw" / p).unlink(missing_ok=True)
        return to

    def messages(self) -> list[dict]:
        f = self.path / "mail.jsonl"
        if not f.exists():
            return []
        # Up to the last newline: `send` may be halfway through adding a line.
        done = f.read_bytes().rpartition(b"\n")[0].decode()
        return [json.loads(line) for line in done.split("\n") if line.strip()]

    def unread(self, power: str) -> list[dict]:
        """Messages from others that this seat has not been shown."""
        f = self.path / "read" / power
        return self._to(power, self.messages()[int(f.read_text()) if f.exists() else 0:])

    def read_mail(self, power: str, last: int = 0, *, ticket: str = "") -> list[dict]:
        """The unread messages, now counted as shown; or the `last` few of the
        whole exchange, or more if more than that are unread. Nothing, and
        nothing counted, for a `wait` whose `ticket` has been replaced."""
        f = self.path / "read" / power
        with self._lock():
            if ticket and self.waiting(power) != ticket:
                return []
            n, all_ = int(_said(f) or 0), self.messages()
            f.parent.mkdir(exist_ok=True)
            _write(f, str(len(all_)))
        new = self._to(power, all_[n:])
        if not last:
            return new
        both = self._to(power, all_, sent=True)
        start = min([len(both) - last, *(both.index(m) for m in new[:1])])
        return both[max(start, 0):]

    @staticmethod
    def _to(power: str, msgs: list[dict], sent: bool = False) -> list[dict]:
        return [m for m in msgs if (m["sender"] == power and sent)
                or (m["sender"] != power and (power in m["to"] or ALL in m["to"]))]

    def inbox(self, power: str) -> list[dict]:
        """Messages to `power`, to everyone, or from `power`, oldest first."""
        return self._to(power, self.messages(), sent=True)

    # -- notes and carry-over notes -------------------------------------------- #
    def notes(self, power: str) -> str:
        f = self.path / "notes" / f"{power}.md"
        return f.read_text() if f.exists() else ""

    def set_notes(self, power: str, text: str) -> None:
        """Replace `power`'s notebook. Only that power is shown it."""
        text = text.strip()[:NOTES_MAX]
        if not text or text == self.notes(power).strip():
            return
        d = self.path / "notes"
        d.mkdir(exist_ok=True)
        _write(d / f"{power}.md", text + "\n")
        with self._lock(), open(self.path / "notes.jsonl", "a") as fh:
            fh.write(json.dumps({"phase": self.phase(), "power": power,
                                 "text": text, "time": time.time()}) + "\n")

    @property
    def carry_over(self) -> bool:
        """Whether this match shows and collects carry-over notes."""
        return bool(self.config.get("carry_over"))

    def _carry_file(self, power: str) -> Path:
        return self.path.parent / "_carry_over" / f"{power}.md"

    def carried(self, power: str) -> str:
        """Carry-over notes earlier players of `power` left, newest last."""
        f = self._carry_file(power)
        return f.read_text() if f.exists() else ""

    def add_carry_over(self, power: str, text: str) -> bool:
        """After the game, `power`'s notes for its next player. Once per match."""
        text = text.strip()[:CARRY_MAX]
        if not (self.carry_over and self.ended() and text):
            return False
        game = self.load()
        f = self._carry_file(power)
        head = f"## {self.name} ("
        with self._lock():
            # Checked under the lock, against the notes file itself, so two callers
            # or a retry after a crash can never leave a second entry.
            if any(line.startswith(head) for line in self.carried(power).splitlines()):
                return False
            f.parent.mkdir(exist_ok=True)
            with open(f, "a") as fh:
                fh.write(f"{head}{self.ended()}; {power} finished with "
                         f"{len(game.powers[power].centers)} centres)\n\n{text}\n\n")
            self._set_config(carried_from=sorted({*self.config.get("carried_from", []), power}))
        self.write_log()
        return True

    # -- the readable record ---------------------------------------------------- #
    def write_log(self) -> None:
        """log.md: the whole match, phase by phase, for whoever studies it after."""
        cfg = self.config
        game = self.load()
        played = [str(k) for k in game.order_history.keys()]
        # Press and notebooks are private until the game is over, like the viewer:
        # a seat that can read the match's files must not find its rivals' plans here.
        mail = self.messages() if self.ended() else []
        notes = []
        if self.ended() and (self.path / "notes.jsonl").exists():
            notes = [json.loads(l) for l in (self.path / "notes.jsonl").read_text().splitlines()
                     if l.strip()]
        players = cfg.get("players") or {}
        out = [f"# {cfg['name']}",
               f"{'Full press' if self.full_press else 'Gunboat'}, "
               + (f"ends after {cfg['max_year']}." if cfg["max_year"] else "no year limit.")]
        if players:
            out += ["", "Seats: " + ", ".join(f"{p} {players[p]}" for p in self.powers
                                              if p in players)]
        # The centres each phase left behind are the next phase's starting state.
        starts = [(str(k), v.get("centers") or {}) for k, v in game.state_history.items()]
        starts.append((game.get_current_phase(),
                       {p: list(game.powers[p].centers) for p in self.powers}))
        after = {ph: nxt for (ph, _), (_, nxt) in zip(starts, starts[1:])}
        # Centres are listed once a year, after its last played phase (a Winter
        # with nothing to build or disband is skipped by the engine).
        year_end = {ph for ph, nxt in zip(played, [*played[1:], None])
                    if nxt is None or nxt[1:5] != ph[1:5]}
        for phase in [*played, *([] if self.ended() else [game.get_current_phase()])]:
            hist = self.history(phase) or {}
            said = [m for m in mail if m["phase"] == phase]
            wrote = [n for n in notes if n["phase"] == phase]
            if not (hist or said or wrote):
                continue
            out += ["", f"## {phase}" + ("" if hist else " (in progress)")]
            if said:
                out += ["", "### Press"] + [
                    f"- {m['sender']} → {', '.join(m['to'])}: {m['body']}" for m in said]
            if hist:
                out += ["", "### Orders"] + [
                    f"- {p}: {', '.join(o)}" for p, o in sorted(hist["orders"].items()) if o]
                if hist.get("results"):
                    out += ["", "Results: " + "; ".join(
                        f"{u} {', '.join(r)}" for u, r in sorted(hist["results"].items()))]
                if hist.get("missing"):
                    out += ["", f"No orders (held): {', '.join(hist['missing'])}"]
                if hist.get("refused"):
                    out += ["", "Refused: " + "; ".join(
                        f"{p}: {', '.join(r)}" for p, r in sorted(hist["refused"].items()))]
            if wrote:
                last = {n["power"]: n["text"] for n in wrote}
                out += ["", "### Notebooks"]
                for p, text in sorted(last.items()):
                    out += [f"- {p}:"] + [f"  > {l}" for l in text.splitlines()]
            if phase in year_end and hist:
                centres = after.get(phase) or {}
                out += ["", "Centres: " + ", ".join(
                    f"{p} {len(centres.get(p) or [])}" for p in
                    sorted(self.powers, key=lambda p: -len(centres.get(p) or [])))]
        if self.ended():
            out += ["", f"## Game over: {self.ended()}", "", ", ".join(
                f"{p} {len(game.powers[p].centers)}" for p in
                sorted(self.powers, key=lambda p: -len(game.powers[p].centers)))]
            for p in cfg.get("carried_from", []):
                entry = self.carried(p).rsplit(f"## {self.name} (", 1)
                if len(entry) == 2:
                    out += ["", f"### Carry-over notes from {p}", "",
                            entry[1].split("\n", 1)[1].strip()]
        _write(self.path / "log.md", "\n".join(out) + "\n")
