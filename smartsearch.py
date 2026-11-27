"""Smart search: finds the stock you meant, even if you misspell the company, the ticker or the CEO.

It uses a "noisy channel" model, a classic piece of AI that early spell checkers and web search
engines used for "Did you mean...". For every stock it asks two questions and multiplies the answers:

    how likely is it that you meant stock C  =  how likely you'd type what you typed, if you meant C
                                              x  how likely you were looking for C in the first place

1. The TYPO MODEL knows which mistakes people really make. Hitting a key right next to the correct
   one, swapping two letters, or typing a letter twice are common, so they count as small mistakes.
   Other changes count as big ones.
2. The POPULARITY MODEL thinks bigger companies are searched for more often. It also LEARNS: every
   time you pick a result for something you typed, that result becomes more likely next time.

Everything runs on the Pi. Nothing is sent anywhere.
"""
import json
import math
import os
import re
import threading
import time

# ---------------------------------------------------------------- cleaning names
# Nasdaq writes names like "Tesla, Inc. Common Stock" or "Coca-Cola Company (The) Common Stock".
# People type "Tesla Inc", "coca cola" or "The Coca-Cola Company". So both sides are cleaned the same
# way first: lower case, "&" becomes "and", punctuation becomes spaces, and words like "Inc" are dropped.
FILLER = {"the", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "llc", "lp",
          "common", "stock", "class", "shares", "ordinary", "depositary", "ads", "adr", "sa", "nv", "ag", "se"}
ALIASES = {"google": "alphabet", "youtube": "alphabet", "facebook": "meta platforms", "instagram": "meta platforms",
           "whatsapp": "meta platforms", "snapchat": "snap"}   # brand names -> the company that owns them
_name_cache = {}


def name_words(text):
    t = (text or "").lower().replace("&", " and ").replace("'", "").replace("’", "")
    return [w for w in re.sub(r"[^a-z0-9]+", " ", t).split() if w not in FILLER]


def clean_name(name):
    """(words, the words joined together, just the letters). Cached, because names don't change."""
    if name not in _name_cache:
        words = name_words(name)
        _name_cache[name] = (words, "".join(words), re.sub(r"[^a-z0-9]", "", (name or "").lower()))
    return _name_cache[name]


def clean_query(query):
    """Clean what was typed once, before checking it against every company."""
    q = name_words(query)
    if len(q) > 1:
        q = [w for w in q if len(w) > 1] or q        # a lone "a" from "Class A" would match almost anything
    return (q, "".join(q)) if q else None


def name_match(cq, name):
    """Spelled right? cq comes from clean_query(). 0 = the whole name, 1 = the start of the name,
    2 = somewhere in the name, None = no match."""
    if not cq:
        return None
    q, qj = cq
    words, joined, letters = clean_name(name)
    if q == words or qj == joined:
        return 0
    if joined.startswith(qj) or letters.startswith(qj):
        return 1
    if all(any(w.startswith(x) for w in words) for x in q) or qj in joined or qj in letters:   # "jp morgan" finds "JPMorgan"
        return 2
    return None


# ---------------------------------------------------------------- 1. the typo model
ROWS = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"]
_KEY_POS = {c: (r, i + (0, 0, 0.25, 0.75)[r]) for r, row in enumerate(ROWS) for i, c in enumerate(row)}


def neighbors(a, b):
    """Are these two keys next to each other on a keyboard?"""
    if a not in _KEY_POS or b not in _KEY_POS:
        return False
    (r1, c1), (r2, c2) = _KEY_POS[a], _KEY_POS[b]
    return abs(r1 - r2) <= 1 and abs(c1 - c2) <= 1.0


def typo_cost(typed, meant):
    """How big the spelling mistakes are, if you meant `meant` but typed `typed`.
    Each step costs 1, except the common ones: a key next to the right one 0.5, two letters swapped 0.6,
    a letter typed twice or a double letter typed once 0.5. (This is a weighted "edit distance".)"""
    n, m = len(typed), len(meant)
    d = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        d[i][0] = d[i - 1][0] + (0.5 if i > 1 and typed[i - 1] == typed[i - 2] else 1)
    for j in range(1, m + 1):
        d[0][j] = d[0][j - 1] + (0.5 if j > 1 and meant[j - 1] == meant[j - 2] else 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            a, b = typed[i - 1], meant[j - 1]
            extra = 0.5 if i > 1 and a == typed[i - 2] else 1              # typed a letter one time too many
            missed = 0.5 if j > 1 and b == meant[j - 2] else 1             # missed one of a double letter
            swap = 0 if a == b else (0.5 if neighbors(a, b) else 1)        # pressed a different key
            best = min(d[i - 1][j] + extra, d[i][j - 1] + missed, d[i - 1][j - 1] + swap)
            if i > 1 and j > 1 and a == meant[j - 2] and typed[i - 2] == b and a != b:
                best = min(best, d[i - 2][j - 2] + 0.6)                     # two letters swapped
            d[i][j] = best
    return d[n][m]


def allowed(length):
    """How big a mistake still counts as a spelling mistake, for a word this long."""
    return 0 if length <= 2 else 1 if length <= 4 else 2 if length <= 7 else 3


def trigrams(word):
    """Pieces of 3 letters, used to quickly find words spelled a bit like another one."""
    w = "^" + word + "$"
    return {w[i:i + 3] for i in range(len(w) - 2)}


def deletes(word):
    """The word with each letter left out once. Two words with one typo between them always share one of these
    (even when two letters are swapped, like "tlsa" and "tsla"). Short words don't have enough 3-letter pieces,
    so this finds them instead. It's the trick used by a fast spell checker called SymSpell."""
    return {word} | {word[:i] + word[i + 1:] for i in range(len(word))}


# ---------------------------------------------------------------- 2. the popularity model (and what it learned)
class Memory:
    """Remembers which stock you picked after typing something, so it can suggest it first next time."""

    def __init__(self, path, size=1000):
        self.path, self.size = path, size
        self.lock = threading.Lock()
        try:
            with open(path) as f:
                self.picks = json.load(f)
        except (OSError, ValueError):
            self.picks = {}

    @staticmethod
    def key(typed):
        return " ".join(name_words(typed)) or (typed or "").strip().lower()

    def learn(self, typed, symbol):
        k = self.key(typed)
        if not k or len(k) > 60:
            return
        with self.lock:
            row = self.picks.pop(k, {})                       # (re)insert, so the newest searches are kept
            row[symbol] = row.get(symbol, 0) + 1
            self.picks[k] = row
            while len(self.picks) > self.size:
                self.picks.pop(next(iter(self.picks)))
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.picks, f)
            os.replace(tmp, self.path)

    def picked(self, typed):
        """{symbol: how many times you picked it} for this search."""
        with self.lock:
            return dict(self.picks.get(self.key(typed), {}))


def popularity(stock, picks):
    """How likely this stock is to be the one you want, before looking at what you typed (as a log)."""
    cap = stock.get("cap") or 0
    return 0.35 * math.log(cap / 1e9 + 1) + 1.5 * math.log(1 + picks.get(stock["symbol"], 0))


# ---------------------------------------------------------------- putting it together
class SmartSearch:
    """Builds a quick-lookup index of every ticker, name word and CEO, and ranks the closest spellings."""

    REBUILD = 600       # rebuild the index at most every 10 minutes (new stocks, new CEOs)

    def __init__(self, memory):
        self.memory = memory
        self.index, self.built, self.building = None, 0, False

    # Every way to find a stock: its ticker, each word of its name, its whole name, and its CEO's name.
    def _build(self, stocks, profiles):
        keys = {}                                             # word -> [(stock symbol, kind)]
        for s in stocks:
            sym = s["symbol"]
            entries = [(sym.lower(), "ticker")]
            words, joined, _ = clean_name(s["name"])
            entries += [(w, "word") for w in set(words) if len(w) >= 3] + [(joined, "name")]
            ceo = (profiles.get(sym) or {}).get("ceo")
            if ceo:
                cw = [w for w in name_words(ceo) if len(w) >= 3 and w not in ("mr", "ms", "mrs", "dr", "jr")]
                entries += [(w, "ceo") for w in cw] + [("".join(cw), "ceo")]
            for k, kind in entries:
                if k:
                    keys.setdefault(k, []).append((sym, kind))
        grams, short = {}, {}
        for k in keys:
            for g in trigrams(k):
                grams.setdefault(g, []).append(k)
            if len(k) <= 8:
                for d in deletes(k):
                    short.setdefault(d, []).append(k)
        return {"keys": keys, "grams": grams, "short": short, "count": len(stocks)}

    def _index(self, stocks, profiles):
        stale = self.index is None or self.index["count"] != len(stocks) or time.time() - self.built > self.REBUILD
        if stale and self.index is None:
            self.index, self.built = self._build(stocks, profiles), time.time()
        elif stale and not self.building:                     # rebuild in the background, keep using the old one
            self.building = True

            def job():
                try:
                    self.index = self._build(stocks, profiles)
                    self.built = time.time()
                finally:
                    self.building = False
            threading.Thread(target=job, daemon=True).start()
        return self.index

    def _closest(self, idx, word, limit=60):
        """Words in the index spelled like `word`, with their typo cost (0 = spelled exactly the same)."""
        counts = {}
        for g in trigrams(word):
            for k in idx["grams"].get(g, ()):
                counts[k] = counts.get(k, 0) + 1
        if len(word) <= 8:                                    # short words: one-typo neighbors go to the front
            for d in deletes(word):
                for k in idx["short"].get(d, ()):
                    counts[k] = counts.get(k, 0) + 100
        best = sorted((k for k in counts if abs(len(k) - len(word)) <= 3), key=lambda k: -counts[k])[:limit]
        out = {}
        for k in best:
            cost = typo_cost(word, k)
            if cost <= allowed(len(k)):
                out[k] = cost
        return out

    def guesses(self, typed, stocks_by_symbol, profiles, skip=(), limit=8):
        """The stocks you most likely meant, best first, for something that didn't match exactly."""
        stocks = list(stocks_by_symbol.values())
        if not stocks:
            return []
        idx = self._index(stocks, profiles)
        picks = self.memory.picked(typed)
        cq = clean_query(typed)
        raw = re.sub(r"[^a-z0-9]", "", (typed or "").lower())
        tries = []                                            # (text to look up, extra cost)
        if cq:
            tries.append((cq[1], 0))
            whole = " ".join(cq[0])
            for alias, cost in self._closest_alias(whole).items():
                if ALIASES[alias]:
                    tries.append(("".join(name_words(ALIASES[alias])), cost))
        if raw and (not cq or raw != cq[1]):
            tries.append((raw, 0))                            # tickers like "BRK/B" or "AT&T" -> "brkb", "att"
        found = {}                                            # symbol -> smallest typo cost

        def note(sym, cost):
            if sym not in skip and sym in stocks_by_symbol and cost < found.get(sym, 99):
                found[sym] = cost

        for text, extra in tries:                             # the whole thing: a ticker, a name or a CEO
            if len(text) < 3:
                continue
            for k, cost in self._closest(idx, text).items():
                for sym, kind in idx["keys"][k]:
                    note(sym, cost + extra)
        if cq and len(cq[0]) > 1:                             # several words: each must be close to a word of the name
            per_word = [self._closest(idx, w) if len(w) >= 3 else {w: 0} for w in cq[0]]
            candidates = {sym for close in per_word for k in close for sym, kind in idx["keys"].get(k, ())
                          if kind in ("word", "ceo")}
            for sym in candidates:
                if sym not in stocks_by_symbol:
                    continue
                have = set(clean_name(stocks_by_symbol[sym]["name"])[0]) | set(name_words((profiles.get(sym) or {}).get("ceo")))
                costs = []
                for w, close in zip(cq[0], per_word):
                    c = [cost for k2, cost in close.items() if k2 in have] + ([0] if any(h.startswith(w) for h in have) else [])
                    costs.append(min(c) if c else None)
                if None not in costs:
                    note(sym, sum(costs))
        # the noisy channel: typo model x popularity model (as logs, so x becomes +)
        ranked = sorted(found, key=lambda sym: -(-2.5 * found[sym] + popularity(stocks_by_symbol[sym], picks)))
        return [stocks_by_symbol[sym] for sym in ranked[:limit]]

    def _closest_alias(self, typed):
        out = {}
        for alias in ALIASES:
            cost = 0 if alias == typed else typo_cost(typed, alias)
            if cost <= allowed(len(alias)):
                out[alias] = cost
        return out
