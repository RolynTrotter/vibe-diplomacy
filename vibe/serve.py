"""`./dip serve` — human seats over HTTP: the same powers a seat has at the CLI.

A small JSON API, bound to 127.0.0.1, for the web page that humans play from.
A seat's token is its key, exactly as with `./dip submit --seat`, so a human is
just another seat and mixes with model seats through the same match files.

    GET  /api/matches                 every match: phase, deadline, seats
    GET  /api/options                 every kind of player, and which can be picked now
    POST /api/new                     {seats: {POWER: player}, map, max_year, deadline}
    POST /api/claim                   {match, power} -> {token}   (open human seats)
    GET  /api/seat                    the seat's board, as data
    GET  /api/seat/map.svg            the current position
    POST /api/seat/submit             {orders: [...]}
    POST /api/seat/ready              {ready: true|false}

The seat routes take the seat's token in an X-Seat header, never in the URL,
so it stays out of paths and logs. Open seats are claimable without a code
(Rolyn: a household game).

Matches created here are hosted: their model seats are played by `./dip run`,
started here and restarted here if it isn't running (after a reboot, say).

Matches live in games/ here, or wherever VIBE_GAMES points (set it in the
LaunchAgent, e.g. ~/Storage/fast/diplomacy/games). The server waits for that
location to appear before doing anything, and the runners it starts inherit it.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

from vibe import board as boardmod
from vibe import mapviz, relay
from diplomacy import Game

from vibe.game import MAPS, ROOT, LateOrders, Match, MatchError, cross_power_convoys, legal_orders

DEADLINES = (3600, 86400)
MAX_MODEL_MATCHES = 3           # live hosted matches with Claude seats: a quota guard
# The page's own homes. Browsers may POST only from these (no cross-site
# requests): this server itself, plus whatever the host adds with --origin or
# VIBE_ORIGINS (space- or comma-separated), e.g. the site that serves play.html.
ORIGINS: set[str] = set()


def set_origins(port: int, extra: list[str] | None = None) -> set[str]:
    env = os.environ.get("VIBE_ORIGINS", "").replace(",", " ").split()
    ORIGINS.clear()
    ORIGINS.update({f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                    *(o.rstrip("/") for o in [*env, *(extra or [])])})
    return ORIGINS


BASIC = {"fake": "Random", "smart": "Smart", "hold": "Hold"}
CLAUDE = {"claude:haiku": "Haiku", "claude:sonnet": "Sonnet"}


def label(spec: str) -> str:
    """How a seat's player is shown: Human, Random, Haiku, Cutie: flint ..."""
    if spec == "human":
        return "Human"
    if spec.startswith("local:"):
        return f"{(relay.config() or {}).get('name', 'Local')}: {spec.split(':', 1)[1]}"
    return BASIC.get(spec) or CLAUDE.get(spec) or spec


def _seats(cfg: dict, powers) -> dict[str, str]:
    """Each power's seat spec: 'human' for humans, else what the runner plays."""
    humans = cfg.get("humans") or {}
    hosted = cfg.get("hosted") or {}
    specs = hosted.get("seats") or {p: hosted.get("model", "fake") for p in powers}
    return {p: "human" if p in humans else specs.get(p, "fake") for p in powers}


def _claude_matches() -> int:
    return sum(1 for m in Match.all() if m.config.get("hosted") and not m.ended()
               and any(v.startswith("claude:") for v in _seats(m.config, m.powers).values()))


def options() -> list[dict]:
    """Every kind of player a seat can have, and whether it can be picked now."""
    out = [{"value": "human", "label": "Human", "available": True, "reason": ""}]
    out += [{"value": v, "label": l, "available": True, "reason": ""} for v, l in BASIC.items()]
    busy = _claude_matches() >= MAX_MODEL_MATCHES
    out += [{"value": v, "label": l, "available": not busy,
             "reason": f"{MAX_MODEL_MATCHES} games with Claude seats already running" if busy else ""}
            for v, l in CLAUDE.items()]
    cfg = relay.config()
    if cfg:
        found = relay.models()
        if found:
            out += [{"value": f"local:{m}", "label": f"Local ({cfg['name']}): {m}",
                     "available": True, "reason": ""} for m in found]
        else:
            out.append({"value": "local:", "label": f"Local ({cfg['name']})",
                        "available": False, "reason": f"{cfg['name']} is not answering"})
    return out


def _summary(match: Match) -> dict:
    cfg = match.config
    game = match.load()
    humans = cfg.get("humans") or {}
    seats = _seats(cfg, match.powers)
    return {
        "name": cfg["name"], "phase": game.get_current_phase(), "ended": match.ended(),
        "press": cfg.get("press", "none"), "max_year": cfg["max_year"],
        "deadline_at": (cfg["phase_started"] + cfg["deadline_s"]
                        if cfg.get("deadline_s") and not match.ended() else None),
        "seats": {p: {"human": p in humans, "open": humans.get(p) == "open",
                      "player": label(seats[p]),
                      "centres": len(game.powers[p].centers)} for p in match.powers},
        "map": cfg.get("map", "standard"),
    }


def season(phase: str) -> str:
    """'F1901M' -> 'Fall 1901'; 'W1901A' -> 'Winter 1901 builds'."""
    if len(phase) < 6:
        return phase
    name = {"S": "Spring", "F": "Fall", "W": "Winter"}.get(phase[0], phase[0])
    kind = {"M": "", "R": " retreats", "A": " builds"}.get(phase[-1], "")
    return f"{name} {phase[1:5]}{kind}"


def seat_state(match: Match, power: str) -> dict:
    game = match.load()
    cfg = match.config
    options = {}
    units = {u.split()[1].split("/")[0]: u for u in game.powers[power].units}
    retreating = {u.split()[1].split("/")[0]: u
                  for u in (game.powers[power].retreats or {})}
    for loc, orders in legal_orders(game, power).items():
        options[loc] = {"unit": units.get(loc) or retreating.get(loc) or loc,
                        "orders": orders,
                        "cross": sorted(cross_power_convoys(game, orders))}
    pending = match.path / "pending" / f"{power}.json"
    submitted = None
    if pending.exists():
        data = json.loads(pending.read_text())
        if data.get("phase") == game.get_current_phase():
            submitted = data["orders"]
    owing = match.owing(game)
    adjust = (len(game.powers[power].centers) - len(game.powers[power].units)
              if game.phase_type == "A" else 0)
    return {
        **_summary(match),
        "power": power, "season": season(game.get_current_phase()),
        "phase_type": game.phase_type,
        "units": list(game.powers[power].units), "centres": sorted(game.powers[power].centers),
        "options": options, "adjust": adjust, "owes": power in owing,
        "submitted": submitted, "ready": power in match.readied(game),
        "ready_count": len([p for p in match.readied(game) if p in owing]),
        "owing_count": len(owing),
        "last": boardmod._my_outcomes(match, game, power),
        "standings": boardmod._standings(game, power),
        "now": time.time(), "deadline_s": cfg.get("deadline_s", 0),
        "names": {abbr: name.title() for name, abbr in game.map.loc_name.items()},
    }


def start_runner(match: Match) -> None:
    """Have `./dip run` play the computer seats; it returns once it has started."""
    seats = _seats(match.config, match.powers)
    played = {p: spec for p, spec in seats.items() if spec != "human"}
    if not played:
        return                              # all humans: nothing for a runner to do
    humans = sorted(p for p, spec in seats.items() if spec == "human")
    cmd = [str(ROOT / "dip"), "run", match.name, "--model", "fake"]
    for p, spec in sorted(played.items()):
        cmd += ["--seat", f"{p}={spec}"]
    if humans:
        cmd += ["--agents", ",".join(humans)]
    done = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300)
    if done.returncode:
        sys.stderr.write(f"runner for {match.name} did not start: "
                         f"{(done.stdout + done.stderr).strip()[-500:]}\n")


def resume_all() -> None:
    from vibe.run import runner_pid
    for m in Match.all():
        if m.config.get("hosted") and not m.ended() and not runner_pid(m):
            start_runner(m)


def create(body: dict) -> Match:
    """A new hosted match.

    `seats` gives each power its player: human (an open seat that anyone
    claims from the lobby), fake
    (Random), smart, hold, claude:haiku, claude:sonnet or local:<model>. The older
    form, `humans` plus one `model` for the rest, still works.
    """
    deadline = int(body.get("deadline") or DEADLINES[0])
    max_year = int(body.get("max_year") or 1904)
    map_name = body.get("map") or "standard"
    if map_name not in MAPS:
        raise MatchError("unknown map")
    powers = sorted(Game(map_name=map_name).powers)
    seats = body.get("seats")
    if not isinstance(seats, dict):
        humans = [str(p).upper() for p in body.get("humans") or []]
        seats = {p: "human" if p in humans else (body.get("model") or "claude:haiku")
                 for p in powers}
    seats = {str(p).upper(): str(v) for p, v in seats.items()}
    if set(seats) != set(powers):
        raise MatchError("give every power a player")
    if "human" not in seats.values():
        raise MatchError("pick at least one power for a human")
    offered = {o["value"]: o for o in options()}
    for p, v in seats.items():
        o = offered.get(v)
        if not o:
            if v.startswith("local:"):
                raise MatchError(f"{(relay.config() or {}).get('name', 'the local server')} "
                                 "isn't answering, or doesn't have that model")
            raise MatchError(f"unknown player for {p}: {v}")
        if not o["available"]:
            raise MatchError(f"{o['label']}: {o['reason']}")
    if deadline not in DEADLINES or not 1901 <= max_year <= 1930:
        raise MatchError("bad settings")
    name = body.get("name") or time.strftime("game-%m%d-%H%M")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise MatchError("names are letters, digits, - and _")
    match = Match.create(name, press="none", max_year=max_year, deadline_s=deadline,
                         map_name=map_name)
    match._set_config(humans={p: "open" for p, v in seats.items() if v == "human"},
                      hosted={"seats": {p: v for p, v in seats.items() if v != "human"}})
    start_runner(match)
    return match


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        line = re.sub(r"/api/seat/[0-9a-f]+", "/api/seat/…", fmt % args)  # tokens are keys
        sys.stderr.write(f"{self.log_date_time_string()} {line}\n")

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin in ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise MatchError("bad Content-Length") from None
        if not 0 <= n <= 100_000:
            raise MatchError("bad Content-Length")
        body = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(body, dict):
            raise MatchError("expected a JSON object")
        return body

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Seat")
        self.end_headers()

    def _seat(self) -> tuple[Match, str]:
        token = (self.headers.get("X-Seat") or "").strip()
        if not re.fullmatch(r"[0-9a-f]{4,64}", token):
            raise MatchError("no such seat")
        match, power = Match.by_token(token)
        if power not in (match.config.get("humans") or {}):
            raise MatchError("no such seat")      # only human seats are served
        return match, power

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                page = (ROOT / "vibe" / "static" / "play.html").read_bytes()
                return self._send(200, page, "text/html; charset=utf-8")
            if path == "/api/options":
                return self._json(200, options())
            if path == "/api/local":
                cfg = relay.config()
                found = relay.models() if cfg else None
                return self._json(200, {
                    "name": cfg["name"] if cfg else None, "models": found or [],
                    "available": bool(found),
                    "reason": ("" if found else "not set up on this host" if not cfg
                               else f"{cfg['name']} is not answering")})
            if path == "/api/matches":
                return self._json(200, [_summary(m) for m in reversed(Match.all())
                                        if m.config.get("hosted")])
            if path == "/api/seat":
                match, power = self._seat()
                match.advance()                    # a passed deadline resolves on a look
                return self._json(200, seat_state(match, power))
            if path == "/api/seat/map.svg":
                match, _ = self._seat()
                svg = mapviz.board_svg(match.load(), orders=False)
                return self._send(200, svg.encode(), "image/svg+xml")
            return self._json(404, {"error": "not found"})
        except MatchError as exc:
            return self._json(400, {"error": str(exc)})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        # No cross-site POSTs: a browser always sends Origin on a POST, and a
        # JSON content type can't be sent cross-site without a preflight.
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ORIGINS:
            return self._json(403, {"error": "not from this site"})
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return self._json(415, {"error": "send JSON"})
        try:
            body = self._body()
            if path == "/api/new":
                return self._json(200, _summary(create(body)))
            if path == "/api/claim":
                match = Match.open(str(body.get("match", "")))
                power = str(body.get("power", "")).upper()
                with match._lock():
                    humans = match.config.get("humans") or {}
                    if humans.get(power) != "open":
                        raise MatchError("that seat is taken")
                    match._set_config(humans={**humans, power: "taken"})
                return self._json(200, {"token": match.config["seats"][power]})
            if path == "/api/seat/submit":
                match, power = self._seat()
                phase = body.get("phase") or None
                try:
                    checked = match.submit(power, [str(o) for o in body.get("orders") or []],
                                           phase=phase)
                except LateOrders as exc:
                    return self._json(409, {"error": str(exc)})
                if not checked.ok:
                    return self._json(400, {"error": "; ".join(checked.errors)})
                return self._json(200, seat_state(match, power))
            if path == "/api/seat/ready":
                match, power = self._seat()
                if not match.set_ready(power, bool(body.get("ready")),
                                       phase=body.get("phase") or None):
                    return self._json(409, {"error": "that phase has already resolved"})
                return self._json(200, seat_state(match, power))
            return self._json(404, {"error": "not found"})
        except (MatchError, ValueError) as exc:
            return self._json(400, {"error": str(exc)})


class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # http.server's bind does a reverse-DNS lookup that can hang; skip it.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def wait_for_storage(log=lambda line: sys.stderr.write(line + "\n"), pause=30.0) -> None:
    """At boot an external drive may mount late: wait for it, saying so, and
    never write anything until it is there."""
    from vibe import game as gamemod
    waited = 0.0
    while not gamemod.storage_ready():
        if waited == 0 or waited % 600 < pause:
            log(f"waiting for match storage at {gamemod.GAMES} (drive not mounted?)")
        time.sleep(pause)
        waited += pause
    log(f"match storage: {gamemod.GAMES}" + (f" (after {waited:.0f}s)" if waited else ""))


def main(args) -> int:
    set_origins(args.port, getattr(args, "origin", None))
    wait_for_storage()
    resume_all()
    server = Server(("127.0.0.1", args.port), Handler)
    print(f"serving human seats on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()
    return 0
