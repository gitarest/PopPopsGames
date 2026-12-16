"""Tests for Wordle — standard library only, no deps.

Three groups:
  * TestWLGameLogic  — pure wordle.py helpers. No server.
  * TestWLScoring    — scoring functions + persistence. No network.
  * TestWLApi        — end-to-end HTTP with cookie-backed sessions.
"""

import http.cookiejar
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import PopPopsGames as server
import wordle


class ApiClient:
    def __init__(self, port):
        self.port = port
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def call(self, path, body=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        with self.opener.open(req) as resp:
            return json.loads(resp.read().decode())

    def sid(self):
        return next((c.value for c in self.jar if c.name == "sid"), None)


class IsolatedScores(unittest.TestCase):
    def setUp(self):
        fd, self._db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._orig_db     = server.DB_FILE
        self._orig_scores = server.SCORES
        self._orig_guesses = server.WORDLE_GUESSES
        self._orig_starts = server.WORDLE_START_WORDS
        server.DB_FILE = self._db_path
        server.init_db()
        server.SCORES = {}
        server.WORDLE_GUESSES = {}
        server.WORDLE_START_WORDS = {}

    def tearDown(self):
        server.DB_FILE = self._orig_db
        server.SCORES  = self._orig_scores
        server.WORDLE_GUESSES = self._orig_guesses
        server.WORDLE_START_WORDS = self._orig_starts
        os.unlink(self._db_path)


# ---------------------------------------------------------------------------
# Pure logic
# ---------------------------------------------------------------------------

class TestWLGameLogic(unittest.TestCase):

    def test_new_game_defaults(self):
        g = wordle.new_game()
        self.assertEqual(g["phase"], "play")
        self.assertEqual(g["guesses"], [])
        self.assertFalse(g["over"])
        self.assertFalse(g["scored"])
        self.assertIn(g["word"], wordle.WORDS)

    def test_correct_guess_wins(self):
        g = wordle.new_game()
        wordle.guess(g, g["word"])
        self.assertEqual(g["phase"], "won")
        self.assertTrue(g["over"])
        self.assertEqual(len(g["guesses"]), 1)

    def test_wrong_guess_continues(self):
        g = wordle.new_game()
        g["word"] = "CRANE"
        wordle.guess(g, "BLAST")
        self.assertEqual(g["phase"], "play")
        self.assertFalse(g["over"])

    def test_six_wrong_guesses_loses(self):
        g = wordle.new_game()
        g["word"] = "CRANE"
        for _ in range(6):
            wordle.guess(g, "BLAST")
        self.assertEqual(g["phase"], "lost")
        self.assertTrue(g["over"])
        self.assertEqual(len(g["guesses"]), 6)

    def test_guess_ignored_after_game_over(self):
        g = wordle.new_game()
        wordle.guess(g, g["word"])
        wordle.guess(g, g["word"])
        self.assertEqual(len(g["guesses"]), 1)

    def test_score_all_correct(self):
        result = wordle._score_guess("CRANE", "CRANE")
        self.assertEqual(result, ["correct"] * 5)

    def test_score_all_absent(self):
        result = wordle._score_guess("BBBBB", "CRANE")
        self.assertEqual(result, ["absent"] * 5)

    def test_score_present(self):
        result = wordle._score_guess("RXXXX", "CRANE")
        self.assertEqual(result[0], "present")

    def test_score_duplicate_letter_handling(self):
        # KEEPS vs ABBEY: only one E in ABBEY, so first E is present, second absent
        result = wordle._score_guess("KEEPS", "ABBEY")
        e_results = [result[i] for i, c in enumerate("KEEPS") if c == "E"]
        self.assertIn("present", e_results)
        self.assertIn("absent", e_results)

    def test_game_state_hides_word_in_play(self):
        g = wordle.new_game()
        st = wordle.game_state(g)
        self.assertIsNone(st["word"])

    def test_game_state_reveals_word_on_loss(self):
        g = wordle.new_game()
        g["word"] = "CRANE"
        for _ in range(6):
            wordle.guess(g, "BLAST")
        st = wordle.game_state(g)
        self.assertEqual(st["word"], "CRANE")

    def test_game_state_letter_states_correct_beats_present(self):
        g = wordle.new_game()
        g["word"] = "CRANE"
        # Inject a guess where C is present (wrong position) directly — avoids needing
        # a valid dict word for the intermediate state; only game_state() logic is under test.
        g["guesses"].append({"word": "SCONE", "result": wordle._score_guess("SCONE", "CRANE")})
        # Second guess: C is correct (right position)
        wordle.guess(g, "CRANE")
        st = wordle.game_state(g)
        self.assertEqual(st["letter_states"].get("C"), "correct")

    def test_word_not_in_list_rejected(self):
        g = wordle.new_game()
        result = wordle.guess(g, "CHEND")
        self.assertFalse(result)
        self.assertTrue(g["invalid_guess"])
        self.assertEqual(len(g["guesses"]), 0)

    def test_valid_word_clears_invalid_flag(self):
        g = wordle.new_game()
        g["word"] = "CRANE"
        wordle.guess(g, "CHEND")
        self.assertTrue(g["invalid_guess"])
        wordle.guess(g, "BLAST")
        self.assertFalse(g["invalid_guess"])
        self.assertEqual(len(g["guesses"]), 1)

    def test_invalid_guess_too_short(self):
        g = wordle.new_game()
        wordle.guess(g, "AB")
        self.assertEqual(len(g["guesses"]), 0)

    def test_invalid_guess_non_alpha(self):
        g = wordle.new_game()
        wordle.guess(g, "AB123")
        self.assertEqual(len(g["guesses"]), 0)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

class TestWLScoring(IsolatedScores):

    def _make_won(self, name=None, attempts=1):
        sess = server.new_session()
        sess["name"] = name
        g = wordle.new_game()
        g["word"] = "CRANE"
        g["phase"] = "won"
        g["over"]  = True
        # Simulate `attempts` guesses
        g["guesses"] = [{"word": "CRANE", "result": ["correct"]*5}]
        if attempts > 1:
            extra = [{"word": "BLAST", "result": ["absent"]*5}] * (attempts - 1)
            g["guesses"] = extra + g["guesses"]
        sess["wl_game"] = g
        return sess

    def _make_lost(self, name=None):
        sess = server.new_session()
        sess["name"] = name
        g = wordle.new_game()
        g["word"]   = "CRANE"
        g["phase"]  = "lost"
        g["over"]   = True
        g["guesses"] = [{"word": "BLAST", "result": ["absent"]*5}] * 6
        sess["wl_game"] = g
        return sess

    def test_loss_recorded_as_seven_in_history(self):
        server.wl_apply_score(self._make_lost("Zoe"))
        self.assertEqual(server.WORDLE_GUESSES["Zoe"]["7"], 1)
        self.assertNotIn("7", server.wordle_guess_history("Zoe"))  # bars stay 1-6

    def test_guess_stats_average_and_pct_solved(self):
        for n in (2, 3, 4):
            server.wl_apply_score(self._make_won("Zoe", attempts=n))
        server.wl_apply_score(self._make_lost("Zoe"))
        st = server.wordle_guess_stats("Zoe")
        self.assertEqual(st["played"], 4)
        self.assertEqual(st["avg"], 4.0)          # (2 + 3 + 4 + 7) / 4
        self.assertEqual(st["pct_solved"], 75)

    def test_guess_stats_empty(self):
        self.assertEqual(server.wordle_guess_stats("Nobody"),
                         {"played": 0, "avg": None, "pct_solved": None})

    def test_backfill_seeds_losses_once(self):
        import sqlite3
        db = sqlite3.connect(self._db_path)
        db.execute("INSERT INTO scores (player, game, won, lost) VALUES ('Zoe','wordle',10,3)")
        db.commit()
        server._backfill_wordle_losses(db)
        server._backfill_wordle_losses(db)     # second run must not add more
        rows = db.execute("SELECT count FROM wordle_guesses WHERE player='Zoe' AND tries=7").fetchall()
        db.close()
        self.assertEqual(rows, [(3,)])

    def test_win_one_guess_gives_six_points(self):
        sess = self._make_won(attempts=1)
        server.wl_apply_score(sess)
        self.assertEqual(server.SCORES["Guest"]["wordle"]["player"], 6)

    def test_win_six_guesses_gives_one_point(self):
        sess = self._make_won(attempts=6)
        server.wl_apply_score(sess)
        self.assertEqual(server.SCORES["Guest"]["wordle"]["player"], 1)

    def test_loss_gives_computer_one_point(self):
        sess = self._make_lost()
        server.wl_apply_score(sess)
        self.assertEqual(server.SCORES["Guest"]["wordle"]["hangman"], 1)
        self.assertEqual(server.SCORES["Guest"]["wordle"]["player"], 0)

    def test_apply_score_fires_once(self):
        sess = self._make_won(attempts=1)
        server.wl_apply_score(sess)
        server.wl_apply_score(sess)
        self.assertEqual(server.SCORES["Guest"]["wordle"]["player"], 6)

    def test_not_over_does_not_score(self):
        sess = server.new_session()
        server.wl_apply_score(sess)
        self.assertNotIn("wordle", server.SCORES.get("Guest", {}))

    def test_named_player_score_persists(self):
        sess = self._make_won(name="Ada", attempts=3)
        server.wl_apply_score(sess)
        loaded = server.load_scores()
        self.assertEqual(loaded["Ada"]["wordle"]["player"], 4)  # 7-3=4

    def test_win_records_guess_history(self):
        sess = self._make_won(name="Ada", attempts=3)
        server.wl_apply_score(sess)
        self.assertEqual(server.wordle_guess_history("Ada")["3"], 1)

    def test_guess_history_zero_filled_for_unseen_tries(self):
        sess = self._make_won(name="Ada", attempts=3)
        server.wl_apply_score(sess)
        history = server.wordle_guess_history("Ada")
        for n in range(1, wordle.MAX_GUESSES + 1):
            self.assertIn(str(n), history)
        self.assertEqual(history["1"], 0)

    def test_guess_history_accumulates_across_wins(self):
        server.wl_apply_score(self._make_won(name="Ada", attempts=2))
        server.wl_apply_score(self._make_won(name="Ada", attempts=2))
        server.wl_apply_score(self._make_won(name="Ada", attempts=5))
        history = server.wordle_guess_history("Ada")
        self.assertEqual(history["2"], 2)
        self.assertEqual(history["5"], 1)

    def test_loss_does_not_record_guess_history(self):
        sess = self._make_lost(name="Ada")
        server.wl_apply_score(sess)
        history = server.wordle_guess_history("Ada")
        self.assertEqual(sum(history.values()), 0)

    def test_guess_history_persists_to_db(self):
        server.wl_apply_score(self._make_won(name="Ada", attempts=4))
        reloaded = server.load_wordle_guesses()
        self.assertEqual(reloaded["Ada"]["4"], 1)

    def test_guess_history_independent_per_player(self):
        server.wl_apply_score(self._make_won(name="Ada", attempts=2))
        server.wl_apply_score(self._make_won(name="Beth", attempts=6))
        self.assertEqual(server.wordle_guess_history("Ada")["2"], 1)
        self.assertEqual(server.wordle_guess_history("Ada")["6"], 0)
        self.assertEqual(server.wordle_guess_history("Beth")["6"], 1)

    def test_guest_wins_share_history_bucket(self):
        server.wl_apply_score(self._make_won(name=None, attempts=1))
        server.wl_apply_score(self._make_won(name=None, attempts=1))
        self.assertEqual(server.wordle_guess_history("Guest")["1"], 2)



class TestWLHints(unittest.TestCase):

    def _game(self, answer, *guesses):
        g = wordle.new_game()
        g["word"] = answer
        for w in guesses:
            wordle.guess(g, w)
        return g

    def test_no_hints_before_first_guess(self):
        self.assertEqual(wordle.hints(self._game("CRANE")), [])

    def test_no_hints_after_game_over(self):
        self.assertEqual(wordle.hints(self._game("CRANE", "CRANE")), [])

    def test_answer_is_always_a_hint(self):
        g = self._game("CRANE", "SLOTH", "ABOUT")
        self.assertIn("CRANE", wordle.hints(g))

    def test_every_hint_fits_every_guess(self):
        g = self._game("CRANE", "SLATE", "BRAND")
        hints = wordle.hints(g)
        self.assertTrue(hints)
        for w in hints:
            for prev in g["guesses"]:
                self.assertEqual(wordle._score_guess(prev["word"], w), prev["result"])

    def test_hints_exclude_words_that_dont_fit(self):
        g = self._game("CRANE", "SLATE")      # S, L, T absent; A, E correct
        hints = wordle.hints(g)
        self.assertNotIn("SLATE", hints)
        for w in hints:
            self.assertNotIn("S", w)
            self.assertEqual(w[2], "A")
            self.assertEqual(w[4], "E")

    def test_showing_hints_counts_once_per_row(self):
        g = self._game("CRANE", "SLOTH")
        wordle.hints(g)                       # seeing the list costs a hint
        wordle.hints(g)                       # reopening on the same row doesn't
        self.assertEqual(g["hints_used"], 1)
        wordle.guess(g, "BRAND")              # typed, not picked — still counted
        wordle.hints(g)
        wordle.guess(g, "CRANE")
        st = wordle.game_state(g)
        self.assertEqual(st["hints_used"], 2)
        self.assertEqual(st["points"], 2)     # won in 3 (4 pts) minus 2 hints

    def test_hint_penalty_never_below_zero(self):
        self.assertEqual(wordle.win_points(6, 3), 0)
        self.assertEqual(wordle.win_points(2), 5)

    def test_no_charge_when_hints_unavailable(self):
        g = self._game("CRANE")
        wordle.hints(g)                       # before the first guess
        self.assertEqual(g["hints_used"], 0)
        wordle.guess(g, "CRANE")
        wordle.hints(g)                       # after the game is over
        self.assertEqual(g["hints_used"], 0)

    def test_points_zero_until_won(self):
        g = self._game("CRANE", "SLOTH")
        self.assertEqual(wordle.game_state(g)["points"], 0)

    def test_rank_puts_double_letters_last(self):
        best = wordle.rank_hints(["EERIE", "ALERT", "SPOON"], [], n=3)
        self.assertEqual(best[-1], "EERIE")      # repeats rank below everything
        self.assertEqual(best[0], "ALERT")       # 5 new common letters

    def test_rank_prefers_untried_common_letters(self):
        guesses = [{"word": "SLATE", "result": ["absent"] * 5}]
        # ROUND tests R, O, U, N (common) + D; CHIMP tests I + C, H, M, P
        self.assertEqual(wordle.rank_hints(["CHIMP", "ROUND"], guesses, n=1), ["ROUND"])

    def test_rank_returns_at_most_n(self):
        g = self._game("CRANE", "SLOTH")
        words = wordle.hints(g)
        best = wordle.rank_hints(words, g["guesses"])
        self.assertLessEqual(len(best), wordle.BEST_PICKS)
        self.assertTrue(set(best) <= set(words))

    def test_hints_are_sorted_answer_words(self):
        hints = wordle.hints(self._game("CRANE", "SLOTH"))
        self.assertEqual(hints, sorted(hints))
        self.assertTrue(set(hints) <= set(wordle.WORDS))


# ---------------------------------------------------------------------------
# End-to-end API
# ---------------------------------------------------------------------------

class TestWLApi(IsolatedScores):

    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.HangmanHandler)
        cls.port  = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls._orig_log = server.HangmanHandler.log_message
        server.HangmanHandler.log_message = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls):
        server.HangmanHandler.log_message = cls._orig_log
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def client(self):
        return ApiClient(self.port)

    def test_state_returns_expected_fields(self):
        st = self.client().call("/wordle/state")
        for f in ("guesses", "phase", "over", "word", "attempts",
                  "max_guesses", "letter_states", "invalid_guess",
                  "score", "total_score", "names", "guess_history",
                  "guess_stats", "hints_used", "points", "start_word"):
            self.assertIn(f, st)

    def test_guess_history_updates_after_win_via_api(self):
        c = self.client()
        c.call("/wordle/new", {})
        word = server.SESSIONS[c.sid()]["wl_game"]["word"]
        st = c.call("/wordle/guess", {"word": word})
        self.assertEqual(st["guess_history"]["1"], 1)

    def test_guess_history_switches_with_name(self):
        c = self.client()
        c.call("/wordle/new", {})
        word = server.SESSIONS[c.sid()]["wl_game"]["word"]
        c.call("/name", {"name": "Zoe"})
        st = c.call("/wordle/guess", {"word": word})
        self.assertEqual(st["guess_history"]["1"], 1)
        c.call("/name", {"name": ""})
        st = c.call("/wordle/state")
        self.assertEqual(st["guess_history"]["1"], 0)

    def test_new_game_resets(self):
        c = self.client()
        st = c.call("/wordle/new", {})
        self.assertEqual(st["phase"], "play")
        self.assertEqual(st["guesses"], [])
        self.assertEqual(st["attempts"], 0)

    def test_correct_guess_wins(self):
        c = self.client()
        c.call("/wordle/new", {})
        word = server.SESSIONS[c.sid()]["wl_game"]["word"]
        st = c.call("/wordle/guess", {"word": word})
        self.assertEqual(st["phase"], "won")

    def test_six_wrong_guesses_loses(self):
        c = self.client()
        c.call("/wordle/new", {})
        g = server.SESSIONS[c.sid()]["wl_game"]
        correct = g["word"]
        wrong = next(w for w in wordle.WORDS if w != correct)
        for _ in range(6):
            c.call("/wordle/guess", {"word": wrong})
        st = c.call("/wordle/state")
        self.assertEqual(st["phase"], "lost")

    def test_invalid_word_rejected_via_api(self):
        c = self.client()
        c.call("/wordle/new", {})
        st = c.call("/wordle/guess", {"word": "CHEND"})
        self.assertTrue(st["invalid_guess"])
        self.assertEqual(st["attempts"], 0)

    def test_score_increments_after_win(self):
        c = self.client()
        c.call("/wordle/new", {})
        word = server.SESSIONS[c.sid()]["wl_game"]["word"]
        st = c.call("/wordle/guess", {"word": word})
        self.assertGreater(st["score"]["player"], 0)

    def test_two_clients_independent(self):
        a, b = self.client(), self.client()
        a.call("/wordle/state")
        ga = server.SESSIONS[a.sid()]["wl_game"]
        ga["word"] = "CRANE"
        st_b = b.call("/wordle/state")
        self.assertNotEqual(st_b.get("word"), "CRANE")

    def test_hints_via_api(self):
        c = self.client()
        c.call("/wordle/new", {})
        self.assertEqual(c.call("/wordle/hints")["count"], 0)
        g = server.SESSIONS[c.sid()]["wl_game"]
        g["word"] = "CRANE"
        c.call("/wordle/guess", {"word": "SLOTH"})
        res = c.call("/wordle/hints")
        self.assertIn("CRANE", res["words"])
        self.assertTrue(set(res["best"]) <= set(res["words"]))
        self.assertLessEqual(len(res["best"]), wordle.BEST_PICKS)
        self.assertEqual(res["count"], len(res["words"]))
        self.assertEqual(server.SESSIONS[c.sid()]["wl_game"]["guesses"][0]["word"], "SLOTH")

    def test_shown_hint_counted_and_points_match_score(self):
        c = self.client()
        c.call("/wordle/new", {})
        server.SESSIONS[c.sid()]["wl_game"]["word"] = "CRANE"
        c.call("/wordle/guess", {"word": "SLOTH"})
        c.call("/wordle/hints")
        c.call("/wordle/hints")                        # same row: no extra charge
        st = c.call("/wordle/guess", {"word": "CRANE"})  # typed by hand
        self.assertEqual(st["hints_used"], 1)
        self.assertEqual(st["points"], 4)              # 5 for 2 guesses, -1 hint
        self.assertEqual(st["score"]["player"], 4)
        self.assertEqual(st["guess_history"]["2"], 1)  # history ignores hints

    def _new_game(self, c, answer="CRANE"):
        st = c.call("/wordle/new", {})
        server.SESSIONS[c.sid()]["wl_game"]["word"] = answer
        return st

    def test_start_word_is_first_guess_of_last_game(self):
        c = self.client()
        c.call("/name", {"name": "Zoe"})
        self.assertIsNone(self._new_game(c)["start_word"])
        c.call("/wordle/guess", {"word": "ZZZZZ"})     # rejected: not remembered
        self.assertIsNone(c.call("/wordle/state")["start_word"])
        c.call("/wordle/guess", {"word": "SLOTH"})
        c.call("/wordle/guess", {"word": "BRAIN"})     # second guess: ignored
        self.assertEqual(self._new_game(c)["start_word"], "SLOTH")
        c.call("/wordle/guess", {"word": "BRAIN"})
        self.assertEqual(self._new_game(c)["start_word"], "BRAIN")

    def test_start_word_survives_restart_and_new_session(self):
        c = self.client()
        c.call("/name", {"name": "Zoe"})
        self._new_game(c)
        c.call("/wordle/guess", {"word": "SLOTH"})
        server.WORDLE_START_WORDS = server.load_wordle_start_words()
        c2 = self.client()
        c2.call("/name", {"name": "Zoe"})
        self.assertEqual(c2.call("/wordle/state")["start_word"], "SLOTH")

    def test_start_word_separate_per_player_and_guest_session(self):
        c = self.client()
        self._new_game(c)
        c.call("/wordle/guess", {"word": "SLOTH"})     # as guest
        self.assertEqual(c.call("/wordle/state")["start_word"], "SLOTH")
        self.assertIsNone(self.client().call("/wordle/state")["start_word"])
        c.call("/name", {"name": "Zoe"})
        self.assertIsNone(c.call("/wordle/state")["start_word"])

    def test_start_word_costs_nothing(self):
        c = self.client()
        self._new_game(c)
        c.call("/wordle/guess", {"word": "SLOTH"})
        word = self._new_game(c)["start_word"]
        c.call("/wordle/guess", {"word": word})
        st = c.call("/wordle/guess", {"word": "CRANE"})
        self.assertEqual((st["hints_used"], st["points"]), (0, 5))


if __name__ == "__main__":
    unittest.main(verbosity=2)
