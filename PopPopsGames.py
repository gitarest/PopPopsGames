"""Pop Pop's Games — HTTP server and session/scoring layer.

Runs Hangman and Tic-Tac-Toe via a pure-stdlib ThreadingHTTPServer.
Game logic lives in hangman.py and tictactoe.py; this file owns routing,
sessions, scoring, and persistence.

Run:  python PopPopsGames.py
Open: http://localhost:8000
"""

import json
import os
import sqlite3
import string
import uuid
from datetime import datetime, timezone, timedelta
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo as _ZI
    _DENVER_TZ = _ZI("America/Denver")
except Exception:
    _DENVER_TZ = None

# Game modules — import under their original names so tests and handler code
# that reference these symbols continue to work without changes.
from hangman import game_state, level_points, new_game, MAX_WRONG          # noqa: F401
from tictactoe import (
    new_game as new_ttt_game,
    game_state as ttt_state,
    check_winner as ttt_check_winner,
    best_move as ttt_best_move,
    random_move as ttt_random_move,
)
from rps import (
    new_game as rps_new_game,
    game_state as rps_game_state,
    play as rps_play,
)
from connectfour import (
    new_game as cf_new_game,
    game_state as cf_game_state,
    drop as cf_drop,
    LEVELS as CF_LEVELS,
    DEFAULT_LEVEL as CF_DEFAULT_LEVEL,
)
from simonsays import (
    new_game as ss_new_game,
    game_state as ss_game_state,
    tap as ss_tap,
    ready as ss_ready,
    early_click as ss_early_click,
)
from blackjack import (
    new_game as bj_new_game,
    game_state as bj_game_state,
    deal as bj_deal,
    hit as bj_hit,
    stand as bj_stand,
    finalize as bj_finalize,
)
from wordle import (
    new_game as wl_new_game,
    game_state as wl_game_state,
    guess as wl_guess,
    hints as wl_hints,
    rank_hints as wl_rank_hints,
    win_points as wl_win_points,
    MAX_GUESSES as MAX_WORDLE_GUESSES,
)
from memory import (
    new_game as memory_new_game,
    game_state as memory_game_state,
    flip as memory_flip,
    clear_mismatch as memory_clear,
)
from wordscramble import (
    new_game as ws_new_game,
    game_state as ws_game_state,
    place as ws_place,
    remove as ws_remove,
    clear_wrong as ws_clear,
)
from tetris import (
    new_game as tet_new_game,
    move as tet_move,
    tick as tet_tick,
    game_state as tet_game_state,
)
from crossword import (
    new_game as cw_new_game,
    set_letter as cw_set_letter,
    clear_letter as cw_clear_letter,
    reveal_letter as cw_reveal_letter,
    game_state as cw_game_state,
)
from matchstick import (
    new_game as ms_new_game,
    move_stick as ms_move_stick,
    reset_puzzle as ms_reset_puzzle,
    give_up as ms_give_up,
    game_state as ms_game_state,
    solve_custom_equation as ms_solve_custom_equation,
    serialize_slots as ms_serialize_slots,
    other_solutions as ms_other_solutions,
    MAX_SHOWN_SOLUTIONS as MS_MAX_SHOWN_SOLUTIONS,
    LEVEL_POINTS as MS_LEVEL_POINTS,
)
from minesweeper import (
    new_game as mw_new_game,
    reveal as mw_reveal,
    flag as mw_flag,
    game_state as mw_game_state,
    LEVEL_POINTS as MW_LEVEL_POINTS,
)
from battleship import (
    new_game as bs_new_game,
    fire as bs_fire,
    randomize_player_fleet as bs_randomize,
    game_state as bs_game_state,
    LEVEL_POINTS as BS_LEVEL_POINTS,
)
from slidepuzzle import (
    new_game as sp_new_game,
    move as sp_move,
    give_up as sp_give_up,
    best_solution as sp_best_solution,
    game_state as sp_game_state,
    pick_image as sp_pick_image,
    LEVEL_POINTS as SP_LEVEL_POINTS,
)
from words import DEFAULT_LEVEL, LEVELS, WORDS_BY_LEVEL                    # noqa: F401

HOST = "0.0.0.0"
PORT = 8000
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

SESSIONS = {}

# Named scores, persisted to disk.
# {name: {game_key: {"player": int, "hangman": int}}}
SCORES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scores.json")
LOG_FILE    = os.path.join(os.path.dirname(os.path.abspath(__file__)), "events.log")
DB_FILE     = os.path.join(os.path.dirname(os.path.abspath(__file__)), "game.db")


def _denver_now():
    utc = datetime.now(timezone.utc)
    if _DENVER_TZ is not None:
        dt = utc.astimezone(_DENVER_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S ") + dt.tzname()
    dt = utc + timedelta(hours=-7)
    return dt.strftime("%Y-%m-%d %H:%M:%S MST")


def log_event(ip, player, game, event):
    """Append one line to events.log: timestamp | ip | player | game | event."""
    label = player or "Guest"
    line = f"{_denver_now()} | {ip or 'unknown'} | {label} | {game} | {event}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css":  "text/css; charset=utf-8",
    ".js":   "application/javascript; charset=utf-8",
    ".png":  "image/png",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif":  "image/gif",
    ".ico":  "image/x-icon",
    ".svg":  "image/svg+xml",
    ".webp": "image/webp",
}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def normalize_name(name):
    """Canonical form: trimmed, capped at 20 chars, Title Cased."""
    return name.strip()[:20].title()


def init_db():
    """Create the scores table if needed; migrate scores.json on first run."""
    try:
        db = sqlite3.connect(DB_FILE)
        db.execute("""CREATE TABLE IF NOT EXISTS scores (
            player TEXT NOT NULL,
            game   TEXT NOT NULL,
            won    INTEGER NOT NULL DEFAULT 0,
            lost   INTEGER NOT NULL DEFAULT 0,
            best   INTEGER NOT NULL DEFAULT 0,
            level  TEXT    NOT NULL DEFAULT '',
            PRIMARY KEY (player, game))""")
        db.execute("""CREATE TABLE IF NOT EXISTS wordle_guesses (
            player TEXT    NOT NULL,
            tries  INTEGER NOT NULL,
            count  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (player, tries))""")
        db.execute("""CREATE TABLE IF NOT EXISTS wordle_start_words (
            player TEXT PRIMARY KEY,
            word   TEXT NOT NULL)""")
        db.commit()
        if os.path.exists(SCORES_FILE):
            try:
                with open(SCORES_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                _migrate_scores_json(db, data)
                os.rename(SCORES_FILE, SCORES_FILE + ".migrated")
            except (OSError, ValueError):
                pass
        _backfill_wordle_losses(db)
        db.close()
    except sqlite3.DatabaseError:
        pass


def _backfill_wordle_losses(db):
    """One-time: guess history used to record wins only. Seed each player's
    no-solve row (tries = MAX_GUESSES + 1) from their Wordle loss count.
    Runs only while no no-solve rows exist, so it never double-counts."""
    no_solve = MAX_WORDLE_GUESSES + 1
    if db.execute("SELECT 1 FROM wordle_guesses WHERE tries = ? LIMIT 1",
                  (no_solve,)).fetchone():
        return
    db.execute(
        """INSERT INTO wordle_guesses (player, tries, count)
           SELECT player, ?, lost FROM scores WHERE game = 'wordle' AND lost > 0""",
        (no_solve,))
    db.commit()


def _migrate_scores_json(db, data):
    """Insert scores.json data into the DB (one-time migration on first startup)."""
    if not isinstance(data, dict):
        return
    for name, val in data.items():
        key = normalize_name(str(name))
        if not key or not isinstance(val, dict):
            continue
        if any(isinstance(v, int) for v in val.values()):
            val = {"hangman": val}
        for game_key, gs in val.items():
            if not isinstance(gs, dict):
                continue
            db.execute(
                """INSERT INTO scores (player, game, won, lost, best, level)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(player, game) DO UPDATE SET
                       won=scores.won + excluded.won,
                       lost=scores.lost + excluded.lost,
                       best=MAX(scores.best, excluded.best),
                       level=CASE WHEN excluded.level != '' THEN excluded.level ELSE scores.level END""",
                (key, game_key,
                 gs.get("player", 0) if isinstance(gs.get("player"), int) else 0,
                 gs.get("hangman", 0) if isinstance(gs.get("hangman"), int) else 0,
                 gs.get("best", 0)   if isinstance(gs.get("best"),   int) else 0,
                 gs.get("level", "") if isinstance(gs.get("level"),  str) else "")
            )
    db.commit()


def load_scores():
    """Return the name→score map from the DB."""
    try:
        db = sqlite3.connect(DB_FILE)
        rows = db.execute(
            "SELECT player, game, won, lost, best, level FROM scores"
        ).fetchall()
        db.close()
    except sqlite3.DatabaseError:
        return {}
    result = {}
    for player, game, won, lost, best, level in rows:
        entry = result.setdefault(player, {})
        entry[game] = {"player": won, "hangman": lost,
                       "best": best, "level": level}
    return result


def save_scores():
    """Write the in-memory SCORES map to DB (best effort, atomic UPSERT)."""
    try:
        db = sqlite3.connect(DB_FILE)
        for player, games in SCORES.items():
            for game, s in games.items():
                db.execute(
                    """INSERT INTO scores (player, game, won, lost, best, level)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(player, game) DO UPDATE SET
                           won=excluded.won, lost=excluded.lost,
                           best=excluded.best, level=excluded.level""",
                    (player, game,
                     s.get("player", 0), s.get("hangman", 0),
                     s.get("best",   0), s.get("level",   ""))
                )
        db.commit()
        db.close()
    except sqlite3.DatabaseError:
        pass


def load_wordle_guesses():
    """Return {player: {tries_str: count}} for every player's Wordle wins."""
    try:
        db = sqlite3.connect(DB_FILE)
        rows = db.execute("SELECT player, tries, count FROM wordle_guesses").fetchall()
        db.close()
    except sqlite3.DatabaseError:
        return {}
    result = {}
    for player, tries, count in rows:
        result.setdefault(player, {})[str(tries)] = count
    return result


def record_wordle_win(player, tries):
    """Increment this player's count of wins that took exactly `tries` guesses."""
    entry = WORDLE_GUESSES.setdefault(player, {})
    key = str(tries)
    entry[key] = entry.get(key, 0) + 1
    try:
        db = sqlite3.connect(DB_FILE)
        db.execute(
            """INSERT INTO wordle_guesses (player, tries, count) VALUES (?,?,1)
               ON CONFLICT(player, tries) DO UPDATE SET count = count + 1""",
            (player, tries)
        )
        db.commit()
        db.close()
    except sqlite3.DatabaseError:
        pass


def record_wordle_loss(player):
    """A no-solve goes in the guess history as MAX_GUESSES + 1 tries."""
    record_wordle_win(player, MAX_WORDLE_GUESSES + 1)


def load_wordle_start_words():
    """Return {player: word}, each named player's latest first guess."""
    try:
        db = sqlite3.connect(DB_FILE)
        rows = db.execute("SELECT player, word FROM wordle_start_words").fetchall()
        db.close()
    except sqlite3.DatabaseError:
        return {}
    return dict(rows)


def record_wordle_start_word(session, word):
    """Remember the first guess of a game for the Start Word button. Named
    players' words are saved; a guest's lasts only for their session, since
    everyone playing as Guest would otherwise share one word."""
    player = session["name"]
    if not player:
        session["wl_start_word"] = word
        return
    if WORDLE_START_WORDS.get(player) == word:
        return
    WORDLE_START_WORDS[player] = word
    try:
        db = sqlite3.connect(DB_FILE)
        db.execute(
            """INSERT INTO wordle_start_words (player, word) VALUES (?,?)
               ON CONFLICT(player) DO UPDATE SET word = excluded.word""",
            (player, word)
        )
        db.commit()
        db.close()
    except sqlite3.DatabaseError:
        pass


def wordle_start_word(session):
    """The word the Start Word button will play, or None if not known yet."""
    if session["name"]:
        return WORDLE_START_WORDS.get(session["name"])
    return session.get("wl_start_word")


def wordle_guess_stats(player):
    """Average guesses (a no-solve counts as MAX_GUESSES + 1) and % solved."""
    counts = WORDLE_GUESSES.get(player, {})
    played = solved = total = 0
    for n in range(1, MAX_WORDLE_GUESSES + 2):
        c = counts.get(str(n), 0)
        played += c
        total += n * c
        if n <= MAX_WORDLE_GUESSES:
            solved += c
    if not played:
        return {"played": 0, "avg": None, "pct_solved": None}
    return {"played": played,
            "avg": round(total / played, 2),
            "pct_solved": round(100 * solved / played)}


def wordle_guess_history(player):
    """This player's win count per guess-count 1..MAX_GUESSES, zero-filled."""
    counts = WORDLE_GUESSES.get(player, {})
    return {str(n): counts.get(str(n), 0) for n in range(1, MAX_WORDLE_GUESSES + 1)}


init_db()
SCORES = load_scores()
WORDLE_GUESSES = load_wordle_guesses()
WORDLE_START_WORDS = load_wordle_start_words()


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def active_score(session, game_key):
    """The per-game score record this session writes to.

    Named players use SCORES[name][game_key]; guests use SCORES["Guest"][game_key].
    """
    name = session["name"] or "Guest"
    return SCORES.setdefault(name, {}).setdefault(
        game_key, {"player": 0, "hangman": 0}
    )


def total_score(session):
    """Sum of player/hangman points across all games for this session."""
    name = session["name"] or "Guest"
    games = SCORES.get(name, {})
    totals = {"player": 0, "hangman": 0}
    for gs in games.values():
        if isinstance(gs, dict):
            totals["player"] += gs.get("player", 0)
            totals["hangman"] += gs.get("hangman", 0)
    return totals


def apply_score(session, ip=None):
    """Award Hangman points exactly once per completed game."""
    game = session["game"]
    if game["scored"]:
        return
    state = game_state(game)
    if not state["over"]:
        return
    score = active_score(session, "hangman")
    if state["won"]:
        score["player"] += level_points(game["level"])
        log_event(ip, session["name"], "hangman", "win")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "hangman", "loss")
    game["scored"] = True
    save_scores()


def ttt_apply_score(session, ip=None):
    """Award TTT points exactly once per completed game."""
    game = session["ttt_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "tictactoe")
    if game["winner"] == "X":
        score["player"] += 1
        log_event(ip, session["name"], "tictactoe", "win")
    elif game["winner"] == "O":
        score["hangman"] += 1
        log_event(ip, session["name"], "tictactoe", "loss")
    else:
        log_event(ip, session["name"], "tictactoe", "draw")
    game["scored"] = True
    if session["name"]:
        save_scores()


def rps_apply_score(session, ip=None):
    """Award RPS points exactly once per completed game."""
    game = session["rps_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "rps")
    if game["result"] == "win":
        score["player"] += 1
        log_event(ip, session["name"], "rps", "win")
    elif game["result"] == "loss":
        score["hangman"] += 1
        log_event(ip, session["name"], "rps", "loss")
    else:
        log_event(ip, session["name"], "rps", "draw")
    game["scored"] = True
    save_scores()


def rps_build_payload(session, ip=None):
    """Score any finished RPS game and build the full client payload."""
    if "rps_game" not in session:
        session["rps_game"] = rps_new_game()
    rps_apply_score(session, ip)
    return {
        **rps_game_state(session["rps_game"]),
        "name": session["name"],
        "score": active_score(session, "rps"),
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


def cf_apply_score(session, ip=None):
    """Award Connect Four points exactly once per completed game."""
    game = session["cf_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "connectfour")
    score.setdefault("level", CF_DEFAULT_LEVEL)
    score.setdefault("speed", None)
    if game["winner"] == "P":
        score["player"] += 1
        log_event(ip, session["name"], "connectfour", "win")
    elif game["winner"] == "C":
        score["hangman"] += 1
        log_event(ip, session["name"], "connectfour", "loss")
    else:
        log_event(ip, session["name"], "connectfour", "draw")
    score["level"] = game.get("level", CF_DEFAULT_LEVEL)
    score["speed"] = game.get("speed", None)
    game["scored"] = True
    save_scores()


def cf_build_payload(session, ip=None):
    """Score any finished Connect Four game and build the full client payload."""
    if "cf_game" not in session:
        session["cf_game"] = cf_new_game()
    cf_apply_score(session, ip)
    score = active_score(session, "connectfour")
    score.setdefault("level", CF_DEFAULT_LEVEL)
    score.setdefault("speed", None)
    return {
        **cf_game_state(session["cf_game"]),
        "name": session["name"],
        "score": score,
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


def ss_apply_score(session, ip=None):
    """Award Simon Says points exactly once per completed game."""
    game = session["ss_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "simonsays")
    score.setdefault("best", 0)
    score.setdefault("level", "easy")
    rounds = len(game["sequence"]) - 1
    score["player"]  += rounds
    score["hangman"] += 1
    if rounds > score["best"]:
        score["best"] = rounds
    score["level"] = game.get("level", "easy")
    log_event(ip, session["name"], "simonsays", f"over:rounds={rounds}")
    game["scored"] = True
    save_scores()


def ss_build_payload(session, ip=None):
    """Score any finished Simon Says game and build the full client payload."""
    if "ss_game" not in session:
        session["ss_game"] = ss_new_game()
    ss_apply_score(session, ip)
    score = active_score(session, "simonsays")
    score.setdefault("best", 0)
    score.setdefault("level", "easy")
    return {
        **ss_game_state(session["ss_game"]),
        "name": session["name"],
        "score": score,
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


def bj_apply_score(session, ip=None):
    """Award Blackjack points once per deck: player or computer wins based on most hands won."""
    game = session["bj_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "blackjack")
    pw, cw = game["player_wins"], game["computer_wins"]
    if pw > cw:
        score["player"] += 1
        log_event(ip, session["name"], "blackjack", f"deck_win:p{pw}-c{cw}")
    elif cw > pw:
        score["hangman"] += 1
        log_event(ip, session["name"], "blackjack", f"deck_loss:p{pw}-c{cw}")
    else:
        log_event(ip, session["name"], "blackjack", f"deck_tie:p{pw}-c{cw}")
    game["scored"] = True
    save_scores()


def bj_build_payload(session, ip=None):
    """Auto-deal first hand if needed, score finished deck, build client payload."""
    if "bj_game" not in session:
        session["bj_game"] = bj_new_game()
    game = session["bj_game"]
    if game["phase"] == "deal":
        bj_deal(game)
        if not game.get("start_logged"):
            log_event(ip, session["name"], "blackjack", "start")
            game["start_logged"] = True
    bj_apply_score(session, ip)
    # Auto-reshuffle: deck ran out naturally — carry tally into fresh deck and deal
    if game["over"] and game["scored"]:
        old = game
        session["bj_game"] = bj_new_game()
        session["bj_game"]["player_wins"]   = old["player_wins"]
        session["bj_game"]["computer_wins"] = old["computer_wins"]
        session["bj_game"]["ties"]          = old["ties"]
        session["bj_game"]["start_logged"]  = True
        bj_deal(session["bj_game"])
    return {
        **bj_game_state(session["bj_game"]),
        "name": session["name"],
        "score": active_score(session, "blackjack"),
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


def wl_apply_score(session, ip=None):
    """Award Wordle points exactly once per completed game."""
    game = session["wl_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "wordle")
    if game["phase"] == "won":
        tries = len(game["guesses"])
        pts = wl_win_points(tries, game.get("hints_used", 0))
        # Guess history records the real number of guesses, hints or not.
        score["player"] += pts
        record_wordle_win(session["name"] or "Guest", tries)
        log_event(ip, session["name"], "wordle", f"win:{tries}_guesses")
    else:
        score["hangman"] += 1
        record_wordle_loss(session["name"] or "Guest")
        log_event(ip, session["name"], "wordle", "loss")
    game["scored"] = True
    save_scores()


def wl_build_payload(session, ip=None):
    """Score any finished Wordle game and build the full client payload."""
    if "wl_game" not in session:
        session["wl_game"] = wl_new_game()
    wl_apply_score(session, ip)
    return {
        **wl_game_state(session["wl_game"]),
        "name":          session["name"],
        "score":         active_score(session, "wordle"),
        "total_score":   total_score(session),
        "names":         sorted(n for n in SCORES if n != "Guest"),
        "guess_history": wordle_guess_history(session["name"] or "Guest"),
        "guess_stats":   wordle_guess_stats(session["name"] or "Guest"),
        "start_word":    wordle_start_word(session),
    }


def memory_apply_score(session, ip=None):
    """Award Memory points exactly once per completed game."""
    game = session["memory_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "memory")
    if game["moves"] <= game["par"]:
        score["player"] += 1
        log_event(ip, session["name"], "memory", f"win:{game['moves']}_moves")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "memory", f"loss:{game['moves']}_moves")
    game["scored"] = True
    save_scores()


def memory_build_payload(session, ip=None):
    """Score any finished Memory game and build the full client payload."""
    if "memory_game" not in session:
        session["memory_game"] = memory_new_game()
    memory_apply_score(session, ip)
    return {
        **memory_game_state(session["memory_game"]),
        "name":        session["name"],
        "score":       active_score(session, "memory"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def ws_apply_score(session, ip=None):
    """Award Word Scramble points exactly once per completed game."""
    game = session["ws_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "wordscramble")
    if game["won"]:
        score["player"] += level_points(game["level"])
        log_event(ip, session["name"], "wordscramble", f"win:{game['level']}")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "wordscramble", "loss")
    game["scored"] = True
    save_scores()


def ws_build_payload(session, ip=None):
    """Score any finished Word Scramble game and build the full client payload."""
    if "ws_game" not in session:
        session["ws_game"] = ws_new_game()
    ws_apply_score(session, ip)
    return {
        **ws_game_state(session["ws_game"]),
        "name":        session["name"],
        "score":       active_score(session, "wordscramble"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def tet_apply_score(session, ip=None):
    """Award Tetris points exactly once per completed game."""
    game = session["tet_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "tetris")
    score.setdefault("best", 0)
    score.setdefault("level", "easy")
    score["player"] += game["level_num"]
    score["hangman"] += 1
    if game["level_num"] > score["best"]:
        score["best"] = game["level_num"]
    score["level"] = game["level"]
    log_event(ip, session["name"], "tetris", f"over:level={game['level_num']}:lines={game['lines']}")
    game["scored"] = True
    save_scores()


def tet_build_payload(session, ip=None):
    """Score any finished Tetris game and build the full client payload."""
    if "tet_game" not in session:
        session["tet_game"] = tet_new_game()
    tet_apply_score(session, ip)
    return {
        **tet_game_state(session["tet_game"]),
        "name":        session["name"],
        "score":       active_score(session, "tetris"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def cw_apply_score(session, ip=None):
    """Award Crossword points exactly once per completed game."""
    game = session["cw_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "crossword")
    if game["hints_used"] == 0:
        score["player"] += level_points(game["level"])
        log_event(ip, session["name"], "crossword", f"solved:{game['level']}:no_hints")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "crossword", f"solved:{game['level']}:hints={game['hints_used']}")
    game["scored"] = True
    save_scores()


def cw_build_payload(session, ip=None):
    """Score any finished Crossword game and build the full client payload."""
    if "cw_game" not in session:
        session["cw_game"] = cw_new_game()
    cw_apply_score(session, ip)
    return {
        **cw_game_state(session["cw_game"]),
        "name":        session["name"],
        "score":       active_score(session, "crossword"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def ms_apply_score(session, ip=None):
    """Award Matchstick Equation points exactly once per completed game.
    Giving up always counts as a loss, regardless of moves_used — even if
    the player replays the revealed solution by hand afterward, `scored`
    is already set here so that replay can't earn a second, un-conceded
    score once give_up() runs."""
    game = session["ms_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "matchstick")
    if not game["gave_up"] and game["moves_used"] <= game["par_moves"]:
        score["player"] += MS_LEVEL_POINTS.get(game["level"], 1)
        log_event(ip, session["name"], "matchstick", f"solved:{game['level']}:moves={game['moves_used']}")
    else:
        score["hangman"] += 1
        reason = "gave_up" if game["gave_up"] else "solved-over-par"
        log_event(ip, session["name"], "matchstick", f"{reason}:{game['level']}:moves={game['moves_used']}")
    game["scored"] = True
    save_scores()


def ms_build_payload(session, ip=None):
    """Score any finished Matchstick Equation game and build the full client payload."""
    if "ms_game" not in session:
        session["ms_game"] = ms_new_game()
    ms_apply_score(session, ip)
    return {
        **ms_game_state(session["ms_game"]),
        "name":        session["name"],
        "score":       active_score(session, "matchstick"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def mw_apply_score(session, ip=None):
    """Award Minesweeper points exactly once per completed game."""
    game = session["mw_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "minesweeper")
    if game["won"]:
        score["player"] += MW_LEVEL_POINTS.get(game["level"], 1)
        log_event(ip, session["name"], "minesweeper", f"win:{game['level']}")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "minesweeper", f"loss:{game['level']}")
    game["scored"] = True
    save_scores()


def mw_build_payload(session, ip=None):
    """Score any finished Minesweeper game and build the full client payload."""
    if "mw_game" not in session:
        session["mw_game"] = mw_new_game()
    mw_apply_score(session, ip)
    return {
        **mw_game_state(session["mw_game"]),
        "name":        session["name"],
        "score":       active_score(session, "minesweeper"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def bs_apply_score(session, ip=None):
    """Award Battleship points exactly once per completed game."""
    game = session["bs_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "battleship")
    if game["won"]:
        score["player"] += BS_LEVEL_POINTS.get(game["level"], 1)
        log_event(ip, session["name"], "battleship", f"win:{game['level']}")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "battleship", f"loss:{game['level']}")
    game["scored"] = True
    save_scores()


def bs_build_payload(session, ip=None):
    """Score any finished Battleship game and build the full client payload."""
    if "bs_game" not in session:
        session["bs_game"] = bs_new_game()
    bs_apply_score(session, ip)
    return {
        **bs_game_state(session["bs_game"]),
        "name":        session["name"],
        "score":       active_score(session, "battleship"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def sp_apply_score(session, ip=None):
    """Award Slide Puzzle points exactly once per completed game."""
    game = session["sp_game"]
    if game["scored"] or not game["over"]:
        return
    score = active_score(session, "slidepuzzle")
    if game["won"]:
        score["player"] += SP_LEVEL_POINTS.get(game["level"], 1)
        log_event(ip, session["name"], "slidepuzzle", f"solved:{game['level']}:moves={game['moves']}")
    else:
        score["hangman"] += 1
        log_event(ip, session["name"], "slidepuzzle", f"gave_up:{game['level']}:moves={game['moves']}")
    game["scored"] = True
    save_scores()


def sp_new_session_game(session, level=None):
    """Fresh puzzle with this player's picture (or a random animal)."""
    old = session.get("sp_game") or {}
    game = sp_new_game(level or old.get("level"),
                       sp_pick_image(session["name"], avoid=old.get("image")))
    game["image_for"] = session["name"]
    return game


def sp_build_payload(session, ip=None):
    """Score any finished Slide Puzzle game and build the full client payload."""
    game = session.get("sp_game")
    # Sessions start nameless, so a puzzle made before the player picked their
    # name has the wrong picture — swap it as long as no tile has moved yet.
    if game is None or (game["moves"] == 0 and not game["over"]
                        and game.get("image_for") != session["name"]):
        session["sp_game"] = sp_new_session_game(session)
    sp_apply_score(session, ip)
    return {
        **sp_game_state(session["sp_game"]),
        "name":        session["name"],
        "score":       active_score(session, "slidepuzzle"),
        "total_score": total_score(session),
        "names":       sorted(n for n in SCORES if n != "Guest"),
    }


def build_payload(session, ip=None):
    """Score any finished Hangman game and build the full client payload."""
    apply_score(session, ip)
    return {
        **game_state(session["game"]),
        "name": session["name"],
        "score": active_score(session, "hangman"),
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


def ttt_build_payload(session, ip=None):
    """Score any finished TTT game and build the full client payload."""
    if "ttt_game" not in session:
        session["ttt_game"] = new_ttt_game()
    ttt_apply_score(session, ip)
    return {
        **ttt_state(session["ttt_game"]),
        "name": session["name"],
        "score": active_score(session, "tictactoe"),
        "total_score": total_score(session),
        "names": sorted(n for n in SCORES if n != "Guest"),
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def new_session():
    """Create a fresh session with all games and guest defaults."""
    return {
        "game": new_game(),
        "ttt_game": new_ttt_game(),
        "rps_game": rps_new_game(),
        "cf_game": cf_new_game(),
        "ss_game": ss_new_game(),
        "bj_game": bj_new_game(),
        "wl_game": wl_new_game(),
        "memory_game": memory_new_game(),
        "ws_game": ws_new_game(),
        "tet_game": tet_new_game(),
        "cw_game": cw_new_game(),
        "ms_game": ms_new_game(),
        "mw_game": mw_new_game(),
        "bs_game": bs_new_game(),
        "name": None,
    }
    # sp_game is created lazily by sp_build_payload, once the name is known.


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class HangmanHandler(BaseHTTPRequestHandler):
    server_version = "PopPopsGames/1.0"

    def get_client_ip(self):
        """Return the real client IP (checks X-Real-IP and X-Forwarded-For set by nginx)."""
        xri = self.headers.get("X-Real-IP", "").strip()
        if xri:
            return xri
        xff = self.headers.get("X-Forwarded-For", "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def get_session_id(self):
        raw = self.headers.get("Cookie")
        if raw:
            jar = cookies.SimpleCookie(raw)
            if "sid" in jar:
                return jar["sid"].value, False
        return uuid.uuid4().hex, True

    def get_session(self):
        sid, is_new = self.get_session_id()
        if sid not in SESSIONS:
            SESSIONS[sid] = new_session()
        return sid, SESSIONS[sid], is_new

    def send_json(self, payload, sid=None, set_cookie=False):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if set_cookie and sid:
            jar = cookies.SimpleCookie()
            jar["sid"] = sid
            jar["sid"]["path"] = "/"
            jar["sid"]["httponly"] = True
            # mccontek.com, www.mccontek.com, and games.mccontek.com all serve
            # this same app (see nginx server_name), but a cookie with no
            # Domain attribute is host-only — a player's session (name, in
            # particular) wouldn't carry over if they land on a different one
            # of those three. Scope it to the whole domain family, but only
            # when actually serving on it — a bare Domain wouldn't match (and
            # the browser would silently drop the cookie) when testing via
            # localhost or a LAN IP.
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            if host == "mccontek.com" or host.endswith(".mccontek.com"):
                jar["sid"]["domain"] = ".mccontek.com"
            self.send_header("Set-Cookie", jar["sid"].OutputString())
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, path):
        """Serve a file from the static/ directory.

        /            → static/index.html  (launcher)
        /hangman     → 301 → /hangman/
        /hangman/    → static/hangman/index.html
        /tictactoe   → 301 → /tictactoe/
        /tictactoe/  → static/tictactoe/index.html

        The 301 redirects ensure the browser's base URL includes the trailing
        slash so relative asset paths (style.css, script.js) resolve correctly.
        """
        if path in ("/hangman", "/tictactoe", "/rps", "/connectfour", "/simonsays", "/blackjack", "/wordle", "/memory", "/wordscramble", "/tetris", "/crossword", "/matchstick", "/minesweeper", "/battleship", "/slidepuzzle"):
            self.send_response(301)
            self.send_header("Location", path + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path in ("/", ""):
            rel = "index.html"
        elif path in ("/hangman/", "/tictactoe/", "/rps/", "/connectfour/", "/simonsays/", "/blackjack/", "/wordle/", "/memory/", "/wordscramble/", "/tetris/", "/crossword/", "/matchstick/", "/minesweeper/", "/battleship/", "/slidepuzzle/"):
            rel = path.lstrip("/") + "index.html"
        else:
            rel = path.lstrip("/")

        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            self.send_error(404, "Not found")
            return

        ctype = CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        ip = self.get_client_ip()
        if self.path in ("/", ""):
            sid, session, is_new = self.get_session()
            log_event(ip, session["name"], "launcher", "visit")
            self.send_static(self.path)
        elif self.path == "/state":
            sid, session, is_new = self.get_session()
            self.send_json(build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/ttt/state":
            sid, session, is_new = self.get_session()
            self.send_json(ttt_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/rps/state":
            sid, session, is_new = self.get_session()
            self.send_json(rps_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/connectfour/state":
            sid, session, is_new = self.get_session()
            self.send_json(cf_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/simonsays/state":
            sid, session, is_new = self.get_session()
            self.send_json(ss_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/blackjack/state":
            sid, session, is_new = self.get_session()
            self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/wordle/state":
            sid, session, is_new = self.get_session()
            self.send_json(wl_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/wordle/hints":
            self.handle_wl_hints()
        elif self.path == "/memory/state":
            sid, session, is_new = self.get_session()
            self.send_json(memory_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/wordscramble/state":
            sid, session, is_new = self.get_session()
            self.send_json(ws_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/tetris/state":
            sid, session, is_new = self.get_session()
            self.send_json(tet_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/crossword/state":
            sid, session, is_new = self.get_session()
            self.send_json(cw_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/matchstick/state":
            sid, session, is_new = self.get_session()
            self.send_json(ms_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/minesweeper/state":
            sid, session, is_new = self.get_session()
            self.send_json(mw_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/battleship/state":
            sid, session, is_new = self.get_session()
            self.send_json(bs_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path == "/slidepuzzle/state":
            sid, session, is_new = self.get_session()
            self.send_json(sp_build_payload(session, ip), sid=sid, set_cookie=is_new)
        elif self.path in ("/hangman/", "/tictactoe/", "/rps/", "/connectfour/", "/simonsays/", "/blackjack/", "/wordle/", "/memory/", "/wordscramble/", "/tetris/", "/crossword/", "/matchstick/", "/minesweeper/", "/battleship/", "/slidepuzzle/"):
            sid, session, is_new = self.get_session()
            game_name = self.path.strip("/")
            log_event(ip, session["name"], game_name, "visit")
            self.send_static(self.path)
        else:
            self.send_static(self.path)

    def do_POST(self):
        if self.path == "/guess":
            self.handle_guess()
        elif self.path == "/new":
            self.handle_new()
        elif self.path == "/name":
            self.handle_name()
        elif self.path == "/ttt/move":
            self.handle_ttt_move()
        elif self.path == "/ttt/new":
            self.handle_ttt_new()
        elif self.path == "/rps/play":
            self.handle_rps_play()
        elif self.path == "/rps/new":
            self.handle_rps_new()
        elif self.path == "/connectfour/drop":
            self.handle_cf_drop()
        elif self.path == "/connectfour/new":
            self.handle_cf_new()
        elif self.path == "/simonsays/new":
            self.handle_ss_new()
        elif self.path == "/simonsays/ready":
            self.handle_ss_ready()
        elif self.path == "/simonsays/tap":
            self.handle_ss_tap()
        elif self.path == "/simonsays/early":
            self.handle_ss_early()
        elif self.path == "/blackjack/new":
            self.handle_bj_new()
        elif self.path == "/blackjack/deal":
            self.handle_bj_deal()
        elif self.path == "/blackjack/hit":
            self.handle_bj_hit()
        elif self.path == "/blackjack/stand":
            self.handle_bj_stand()
        elif self.path == "/blackjack/finalize":
            self.handle_bj_finalize()
        elif self.path == "/wordle/new":
            self.handle_wl_new()
        elif self.path == "/wordle/guess":
            self.handle_wl_guess()
        elif self.path == "/memory/new":
            self.handle_memory_new()
        elif self.path == "/memory/flip":
            self.handle_memory_flip()
        elif self.path == "/memory/clear":
            self.handle_memory_clear()
        elif self.path == "/wordscramble/new":
            self.handle_ws_new()
        elif self.path == "/wordscramble/place":
            self.handle_ws_place()
        elif self.path == "/wordscramble/remove":
            self.handle_ws_remove()
        elif self.path == "/wordscramble/clear":
            self.handle_ws_clear()
        elif self.path == "/tetris/new":
            self.handle_tetris_new()
        elif self.path == "/tetris/move":
            self.handle_tetris_move()
        elif self.path == "/tetris/tick":
            self.handle_tetris_tick()
        elif self.path == "/crossword/new":
            self.handle_cw_new()
        elif self.path == "/crossword/letter":
            self.handle_cw_letter()
        elif self.path == "/crossword/clear":
            self.handle_cw_clear()
        elif self.path == "/crossword/reveal":
            self.handle_cw_reveal()
        elif self.path == "/matchstick/new":
            self.handle_ms_new()
        elif self.path == "/matchstick/move":
            self.handle_ms_move()
        elif self.path == "/matchstick/reset":
            self.handle_ms_reset()
        elif self.path == "/matchstick/solve":
            self.handle_ms_solve()
        elif self.path == "/matchstick/give_up":
            self.handle_ms_give_up()
        elif self.path == "/minesweeper/new":
            self.handle_mw_new()
        elif self.path == "/minesweeper/reveal":
            self.handle_mw_reveal()
        elif self.path == "/minesweeper/flag":
            self.handle_mw_flag()
        elif self.path == "/battleship/new":
            self.handle_bs_new()
        elif self.path == "/battleship/fire":
            self.handle_bs_fire()
        elif self.path == "/battleship/randomize":
            self.handle_bs_randomize()
        elif self.path == "/slidepuzzle/new":
            self.handle_sp_new()
        elif self.path == "/slidepuzzle/move":
            self.handle_sp_move()
        elif self.path == "/slidepuzzle/give_up":
            self.handle_sp_give_up()
        elif self.path == "/slidepuzzle/best_solve":
            self.handle_sp_best_solve()
        else:
            self.send_error(404, "Not found")

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")) or {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def handle_guess(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        game = session["game"]
        data = self.read_json_body()
        letter = str(data.get("letter", "")).strip().upper()

        state = game_state(game)
        valid = (
            not state["over"]
            and len(letter) == 1
            and letter in string.ascii_uppercase
        )
        if valid and letter not in game["guessed"]:
            if not game.get("start_logged"):
                log_event(ip, session["name"], "hangman", f"start:{game['level']}")
                game["start_logged"] = True
            game["guessed"].append(letter)
            if letter not in game["word"]:
                game["wrong"] += 1

        self.send_json(build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["game"]["level"]
        session["game"] = new_game(level)
        session["game"]["start_logged"] = True
        log_event(ip, session["name"], "hangman", f"start:{level}")
        self.send_json(build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_name(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        name = normalize_name(str(data.get("name", "")))
        if name and name != "Guest":
            session["name"] = name
            if name not in SCORES:
                SCORES[name] = {}
                save_scores()
        else:
            session["name"] = None
        log_event(ip, session["name"], "session", "name_set")
        self.send_json(build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ttt_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["ttt_game"].get("level", "expert")
        session["ttt_game"] = new_ttt_game(level)
        session["ttt_game"]["start_logged"] = True
        log_event(ip, session["name"], "tictactoe", "start")
        self.send_json(ttt_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ttt_move(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ttt_game" not in session:
            session["ttt_game"] = new_ttt_game()
        game = session["ttt_game"]
        data = self.read_json_body()
        cell = data.get("cell")

        if (not game["over"]
                and isinstance(cell, int)
                and 0 <= cell <= 8
                and game["board"][cell] is None):
            if not game.get("start_logged"):
                log_event(ip, session["name"], "tictactoe", "start")
                game["start_logged"] = True
            game["board"][cell] = "X"
            winner = ttt_check_winner(game["board"])
            if winner:
                game["winner"] = winner
                game["over"] = True
            else:
                ai_fn = ttt_random_move if game.get("level") == "easy" else ttt_best_move
                ai = ai_fn(game["board"])
                if ai is not None:
                    game["board"][ai] = "O"
                    winner = ttt_check_winner(game["board"])
                    if winner:
                        game["winner"] = winner
                        game["over"] = True

        self.send_json(ttt_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_rps_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        session["rps_game"] = rps_new_game()
        session["rps_game"]["start_logged"] = True
        log_event(ip, session["name"], "rps", "start")
        self.send_json(rps_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_rps_play(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "rps_game" not in session:
            session["rps_game"] = rps_new_game()
        data = self.read_json_body()
        choice = str(data.get("choice", "")).strip().lower()
        if not session["rps_game"].get("start_logged"):
            log_event(ip, session["name"], "rps", "start")
            session["rps_game"]["start_logged"] = True
        rps_play(session["rps_game"], choice)
        self.send_json(rps_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cf_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        requested = str(data.get("level", "")).strip().lower()
        if requested in CF_LEVELS:
            level = requested
        elif session["name"]:
            level = active_score(session, "connectfour").get("level", CF_DEFAULT_LEVEL)
        else:
            level = session["cf_game"].get("level", CF_DEFAULT_LEVEL)
        try:
            speed = round(float(data["speed"]), 2)
            speed = max(0.1, min(1.0, speed))
        except (KeyError, TypeError, ValueError):
            speed = None
        session["cf_game"] = cf_new_game(level)
        session["cf_game"]["speed"] = speed
        session["cf_game"]["start_logged"] = True
        log_event(ip, session["name"], "connectfour", f"start:{level}")
        self.send_json(cf_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cf_drop(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "cf_game" not in session:
            session["cf_game"] = cf_new_game()
        data = self.read_json_body()
        col = data.get("col")
        try:
            speed = round(float(data["speed"]), 2)
            session["cf_game"]["speed"] = max(0.1, min(1.0, speed))
        except (KeyError, TypeError, ValueError):
            pass
        if isinstance(col, int) and 0 <= col < 7:
            if not session["cf_game"].get("start_logged"):
                log_event(ip, session["name"], "connectfour", f"start:{session['cf_game']['level']}")
                session["cf_game"]["start_logged"] = True
            cf_drop(session["cf_game"], col)
        self.send_json(cf_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ss_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        requested = str(data.get("level", "")).strip().lower()
        if requested in ("easy", "medium", "hard"):
            level = requested
        elif session["name"]:
            level = active_score(session, "simonsays").get("level", "easy")
        else:
            level = "easy"
        session["ss_game"] = ss_new_game(level)
        session["ss_game"]["start_logged"] = True
        log_event(ip, session["name"], "simonsays", f"start:{level}")
        self.send_json(ss_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ss_ready(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ss_game" not in session:
            session["ss_game"] = ss_new_game()
        ss_ready(session["ss_game"])
        self.send_json(ss_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ss_early(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ss_game" not in session:
            session["ss_game"] = ss_new_game()
        ss_early_click(session["ss_game"])
        log_event(ip, session["name"], "simonsays", "early-click")
        self.send_json(ss_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ss_tap(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ss_game" not in session:
            session["ss_game"] = ss_new_game()
        game = session["ss_game"]
        data = self.read_json_body()
        color = str(data.get("color", "")).strip().lower()
        if not game.get("start_logged"):
            log_event(ip, session["name"], "simonsays", f"start:{game.get('level','easy')}")
            game["start_logged"] = True
        ss_tap(game, color)
        self.send_json(ss_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bj_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        old = session.get("bj_game", {})
        session["bj_game"] = bj_new_game()
        # Preserve running tally across decks
        session["bj_game"]["player_wins"]   = old.get("player_wins", 0)
        session["bj_game"]["computer_wins"] = old.get("computer_wins", 0)
        session["bj_game"]["ties"]          = old.get("ties", 0)
        bj_deal(session["bj_game"])
        session["bj_game"]["start_logged"] = True
        log_event(ip, session["name"], "blackjack", "start")
        self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bj_deal(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bj_game" not in session:
            session["bj_game"] = bj_new_game()
        bj_deal(session["bj_game"])
        self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bj_hit(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bj_game" not in session:
            session["bj_game"] = bj_new_game()
        bj_hit(session["bj_game"])
        self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bj_stand(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bj_game" not in session:
            session["bj_game"] = bj_new_game()
        bj_stand(session["bj_game"])
        self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bj_finalize(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bj_game" not in session:
            session["bj_game"] = bj_new_game()
        bj_finalize(session["bj_game"])
        self.send_json(bj_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_wl_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        session["wl_game"] = wl_new_game()
        session["wl_game"]["start_logged"] = True
        log_event(ip, session["name"], "wordle", "start")
        self.send_json(wl_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_wl_guess(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "wl_game" not in session:
            session["wl_game"] = wl_new_game()
        data = self.read_json_body()
        word = str(data.get("word", "")).strip().upper()
        if not session["wl_game"].get("start_logged"):
            log_event(ip, session["name"], "wordle", "start")
            session["wl_game"]["start_logged"] = True
        game = session["wl_game"]
        first_guess = not game["guesses"]
        wl_guess(game, word)
        if first_guess and game["guesses"]:   # accepted, not an invalid word
            record_wordle_start_word(session, game["guesses"][0]["word"])
        self.send_json(wl_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_wl_hints(self):
        sid, session, is_new = self.get_session()
        if "wl_game" not in session:
            session["wl_game"] = wl_new_game()
        game = session["wl_game"]
        words = wl_hints(game)
        best = wl_rank_hints(words, game["guesses"]) if len(words) > 1 else []
        self.send_json({"words": words, "best": best, "count": len(words)},
                       sid=sid, set_cookie=is_new)

    def handle_memory_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        theme = str(data.get("theme", "")).strip().lower()
        level = str(data.get("level", "")).strip().lower()
        session["memory_game"] = memory_new_game(
            theme or session["memory_game"].get("theme"),
            level or session["memory_game"].get("level"),
        )
        session["memory_game"]["start_logged"] = True
        log_event(ip, session["name"], "memory", f"start:{session['memory_game']['theme']}:{session['memory_game']['level']}")
        self.send_json(memory_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_memory_flip(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "memory_game" not in session:
            session["memory_game"] = memory_new_game()
        data = self.read_json_body()
        index = data.get("index")
        if not session["memory_game"].get("start_logged"):
            log_event(ip, session["name"], "memory", f"start:{session['memory_game']['theme']}")
            session["memory_game"]["start_logged"] = True
        if isinstance(index, int):
            memory_flip(session["memory_game"], index)
        self.send_json(memory_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_memory_clear(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "memory_game" not in session:
            session["memory_game"] = memory_new_game()
        memory_clear(session["memory_game"])
        self.send_json(memory_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ws_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["ws_game"].get("level")
        session["ws_game"] = ws_new_game(level)
        session["ws_game"]["start_logged"] = True
        log_event(ip, session["name"], "wordscramble", f"start:{session['ws_game']['level']}")
        self.send_json(ws_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ws_place(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ws_game" not in session:
            session["ws_game"] = ws_new_game()
        data = self.read_json_body()
        index = data.get("index")
        if not session["ws_game"].get("start_logged"):
            log_event(ip, session["name"], "wordscramble", f"start:{session['ws_game']['level']}")
            session["ws_game"]["start_logged"] = True
        if isinstance(index, int):
            ws_place(session["ws_game"], index)
        self.send_json(ws_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ws_remove(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ws_game" not in session:
            session["ws_game"] = ws_new_game()
        data = self.read_json_body()
        index = data.get("index")
        if isinstance(index, int):
            ws_remove(session["ws_game"], index)
        self.send_json(ws_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ws_clear(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ws_game" not in session:
            session["ws_game"] = ws_new_game()
        ws_clear(session["ws_game"])
        self.send_json(ws_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_tetris_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["tet_game"].get("level")
        session["tet_game"] = tet_new_game(level)
        session["tet_game"]["start_logged"] = True
        log_event(ip, session["name"], "tetris", f"start:{session['tet_game']['level']}")
        self.send_json(tet_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_tetris_move(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "tet_game" not in session:
            session["tet_game"] = tet_new_game()
        data = self.read_json_body()
        action = str(data.get("action", "")).strip().lower()
        if not session["tet_game"].get("start_logged"):
            log_event(ip, session["name"], "tetris", f"start:{session['tet_game']['level']}")
            session["tet_game"]["start_logged"] = True
        if action in ("left", "right", "rotate", "soft_drop", "hard_drop"):
            tet_move(session["tet_game"], action)
        self.send_json(tet_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_tetris_tick(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "tet_game" not in session:
            session["tet_game"] = tet_new_game()
        tet_tick(session["tet_game"])
        self.send_json(tet_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cw_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["cw_game"].get("level")
        session["cw_game"] = cw_new_game(level)
        session["cw_game"]["start_logged"] = True
        log_event(ip, session["name"], "crossword", f"start:{session['cw_game']['level']}")
        self.send_json(cw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cw_letter(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "cw_game" not in session:
            session["cw_game"] = cw_new_game()
        data = self.read_json_body()
        row, col, letter = data.get("row"), data.get("col"), data.get("letter")
        if not session["cw_game"].get("start_logged"):
            log_event(ip, session["name"], "crossword", f"start:{session['cw_game']['level']}")
            session["cw_game"]["start_logged"] = True
        if isinstance(row, int) and isinstance(col, int):
            cw_set_letter(session["cw_game"], row, col, letter)
        self.send_json(cw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cw_clear(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "cw_game" not in session:
            session["cw_game"] = cw_new_game()
        data = self.read_json_body()
        row, col = data.get("row"), data.get("col")
        if isinstance(row, int) and isinstance(col, int):
            cw_clear_letter(session["cw_game"], row, col)
        self.send_json(cw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_cw_reveal(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "cw_game" not in session:
            session["cw_game"] = cw_new_game()
        data = self.read_json_body()
        row, col = data.get("row"), data.get("col")
        if isinstance(row, int) and isinstance(col, int):
            cw_reveal_letter(session["cw_game"], row, col)
        self.send_json(cw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ms_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["ms_game"].get("level")
        session["ms_game"] = ms_new_game(level)
        session["ms_game"]["start_logged"] = True
        log_event(ip, session["name"], "matchstick", f"start:{session['ms_game']['level']}")
        self.send_json(ms_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ms_move(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ms_game" not in session:
            session["ms_game"] = ms_new_game()
        data = self.read_json_body()
        from_index, from_seg = data.get("from_index"), data.get("from_seg")
        to_index, to_seg = data.get("to_index"), data.get("to_seg")
        if not session["ms_game"].get("start_logged"):
            log_event(ip, session["name"], "matchstick", f"start:{session['ms_game']['level']}")
            session["ms_game"]["start_logged"] = True
        if isinstance(from_index, int) and isinstance(to_index, int) and isinstance(from_seg, str) and isinstance(to_seg, str):
            ms_move_stick(session["ms_game"], from_index, from_seg, to_index, to_seg)
        self.send_json(ms_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ms_reset(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ms_game" not in session:
            session["ms_game"] = ms_new_game()
        ms_reset_puzzle(session["ms_game"])
        log_event(ip, session["name"], "matchstick", "reset")
        self.send_json(ms_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ms_give_up(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "ms_game" not in session:
            session["ms_game"] = ms_new_game()
        ms_give_up(session["ms_game"])
        self.send_json(ms_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_ms_solve(self):
        """Stateless: computes a minimum-move solution for a user-typed equation
        without touching the player's actual in-progress ms_game session."""
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        text = str(data.get("equation", ""))
        try:
            result = ms_solve_custom_equation(text)
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, sid=sid, set_cookie=is_new)
            return
        if result is None:
            self.send_json({
                "ok": False,
                "error": "I couldn't find a way to fix that with the same number of "
                         "matchsticks — try a different equation!",
            }, sid=sid, set_cookie=is_new)
            return
        original_slots, moves, moves_needed = result
        log_event(ip, session["name"], "matchstick", f"solve_custom:{text.strip()}:{moves_needed}_moves")
        # Every answer that takes that same (minimum) number of moves, so
        # Show Me can step through them when there's more than one.
        answers = ms_other_solutions(original_slots, moves_needed) if moves_needed else []

        def as_dicts(ms):
            return [{"from_index": fi, "from_seg": fs, "to_index": ti, "to_seg": ts}
                    for (fi, fs, ti, ts) in ms]

        self.send_json({
            "ok": True,
            "moves_needed": moves_needed,
            "original_slots": ms_serialize_slots(original_slots),
            "solution": as_dicts(moves),
            "solutions": [{"equation": a["equation"], "moves": as_dicts(a["moves"])}
                          for a in answers[:MS_MAX_SHOWN_SOLUTIONS]],
            "solutions_count": len(answers),
        }, sid=sid, set_cookie=is_new)

    def handle_mw_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["mw_game"].get("level")
        session["mw_game"] = mw_new_game(level)
        session["mw_game"]["start_logged"] = True
        log_event(ip, session["name"], "minesweeper", f"start:{session['mw_game']['level']}")
        self.send_json(mw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_mw_reveal(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "mw_game" not in session:
            session["mw_game"] = mw_new_game()
        data = self.read_json_body()
        row, col = data.get("row"), data.get("col")
        if not session["mw_game"].get("start_logged"):
            log_event(ip, session["name"], "minesweeper", f"start:{session['mw_game']['level']}")
            session["mw_game"]["start_logged"] = True
        if isinstance(row, int) and isinstance(col, int):
            mw_reveal(session["mw_game"], row, col)
        self.send_json(mw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_mw_flag(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "mw_game" not in session:
            session["mw_game"] = mw_new_game()
        data = self.read_json_body()
        row, col = data.get("row"), data.get("col")
        if isinstance(row, int) and isinstance(col, int):
            mw_flag(session["mw_game"], row, col)
        self.send_json(mw_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bs_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or session["bs_game"].get("level")
        session["bs_game"] = bs_new_game(level)
        session["bs_game"]["start_logged"] = True
        log_event(ip, session["name"], "battleship", f"start:{session['bs_game']['level']}")
        self.send_json(bs_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bs_fire(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bs_game" not in session:
            session["bs_game"] = bs_new_game()
        data = self.read_json_body()
        row, col = data.get("row"), data.get("col")
        if not session["bs_game"].get("start_logged"):
            log_event(ip, session["name"], "battleship", f"start:{session['bs_game']['level']}")
            session["bs_game"]["start_logged"] = True
        if isinstance(row, int) and isinstance(col, int):
            bs_fire(session["bs_game"], row, col)
        self.send_json(bs_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_bs_randomize(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "bs_game" not in session:
            session["bs_game"] = bs_new_game()
        bs_randomize(session["bs_game"])
        self.send_json(bs_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_sp_new(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        data = self.read_json_body()
        level = str(data.get("level", "")).strip().lower() or None
        session["sp_game"] = sp_new_session_game(session, level)
        session["sp_game"]["start_logged"] = True
        log_event(ip, session["name"], "slidepuzzle", f"start:{session['sp_game']['level']}")
        self.send_json(sp_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_sp_move(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "sp_game" not in session:
            sp_build_payload(session, ip)
        data = self.read_json_body()
        index = data.get("index")
        if not session["sp_game"].get("start_logged"):
            log_event(ip, session["name"], "slidepuzzle", f"start:{session['sp_game']['level']}")
            session["sp_game"]["start_logged"] = True
        if isinstance(index, int):
            sp_move(session["sp_game"], index)
        self.send_json(sp_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_sp_give_up(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "sp_game" not in session:
            sp_build_payload(session, ip)
        sp_give_up(session["sp_game"])
        self.send_json(sp_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def handle_sp_best_solve(self):
        sid, session, is_new = self.get_session()
        ip = self.get_client_ip()
        if "sp_game" not in session:
            sp_build_payload(session, ip)
        game = session["sp_game"]
        if game["over"] and game.get("best_solution") is None:
            best = sp_best_solution(game)
            log_event(ip, session["name"], "slidepuzzle",
                      f"best_solve:{game['level']}:best={len(best)}:player={game['moves']}"
                      + (":gave_up" if game["gave_up"] else ""))
        self.send_json(sp_build_payload(session, ip), sid=sid, set_cookie=is_new)

    def log_message(self, fmt, *args):
        print("[PopPopsGames] " + (fmt % args))


def main():
    srv = ThreadingHTTPServer((HOST, PORT), HangmanHandler)
    log_event("server", "-", "server", "restart")
    print(f"Pop Pop's Games running at http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        srv.server_close()


if __name__ == "__main__":
    main()
