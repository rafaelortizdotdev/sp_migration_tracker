"""Static resolution of the SQL a Snowflake JavaScript procedure passes to sqlText.

The analysis over-approximates on purpose: every value a variable may hold is
analyzed (all assignments, every array element, both ternary branches), and
anything only known at runtime becomes the placeholder PH. Callers drop any
table whose name touches PH and flag the statement as dynamic.

DYN marks a part of a statement that was built at runtime from something other
than a string literal (a variable, a method call, a template expression). Its
value may still be known, so its tables are kept, but the statement counts as
dynamic SQL. Both markers are removed before the SQL is parsed.

Supported: var/let/const with function and block scope, function parameters,
=, +=, x = x + ..., + concatenation, ternaries, '...', "...", `...${}`, escapes,
array literals with [i], .push(), for...of, .forEach/.map callbacks, object
literal properties (m.sql), .replace/.replaceAll/.toUpperCase/.toLowerCase/
.trim/.concat, quoted "sqlText" keys and the {sqlText} shorthand. Regex
literals and comments are skipped. Anything else becomes PH.
"""
import re
from bisect import bisect_right
from typing import Dict, List, Optional, Set, Tuple

PH = "__JSVAR__"
DYN = "\x01"
MAX_BODY = 2_000_000   # characters; larger bodies are not resolved
MAX_ALTS = 64          # alternatives per expression; more becomes PH
MAX_DEPTH = 24         # nesting of variable / expression resolution

_IDENT = r"[A-Za-z_$][\w$]*"
_FULL_IDENT = re.compile(rf"{_IDENT}$")
_WORD = re.compile(r"[\w$]+")
_WS = re.compile(r"\s*")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
_HEX = re.compile(r"x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|u\{([0-9A-Fa-f]{1,6})\}")
_REGEX_AFTER_PUNCT = set("(,=:[!&|?{};+-*%<>~^")
_REGEX_AFTER_WORD = {"return", "typeof", "case", "do", "else", "in", "of", "new",
                     "delete", "void", "throw", "instanceof", "yield", "await"}
_CONTROL_WORDS = {"if", "for", "while", "switch", "catch", "with"}
_ASSIGN_PREV = tuple("=!<>+-*/%&|^?")
_CONTINUES_AFTER = set("+-*/%&|^?:=,(<>!.")
_CONTINUES_BEFORE = ("+", ".", "?", ":", "&&", "||")
_CASE_METHODS = {"toUpperCase": str.upper, "toLowerCase": str.lower}
_ASSIGN = re.compile(rf"(?<![\w$.])(?:(var|let|const)\s+)?({_IDENT})\s*(\+?=)(?![=>])")
_DECL_ONLY = re.compile(rf"(?<![\w$.])(var|let|const)\s+({_IDENT})\s*(?=[;,\n]|$)")
_FOR_OF = re.compile(rf"\(\s*(?:(var|let|const)\s+)?({_IDENT})\s+of\s+")
_PUSH = re.compile(rf"(?<![\w$.])({_IDENT})\s*\.\s*push\s*\(")
_SQLTEXT_KEY = re.compile(r"(?<![\w$])(([\"']?)sqlText\2)\s*:\s*")
_SHORTHAND = re.compile(r"[{,]\s*sqlText\s*(?=[,}])")


# ---------------------------------------------------------------------------
# Lexical helpers

def _read(s: str, i: int):
    """Read the string literal at s[i]. Returns (pieces, end, closed); pieces are
    str or ("expr", text, offset) for each ${...} of a template literal."""
    q, n = s[i], len(s)
    pieces: list = []
    buf: List[str] = []
    i += 1
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            hx = _HEX.match(s, i + 1)
            if hx:
                code = int(next(g for g in hx.groups() if g), 16)
                buf.append(chr(code) if code <= 0x10FFFF else "")
                i = hx.end()
            elif s[i + 1] == "\n":
                i += 2
            elif s.startswith("\r\n", i + 1):
                i += 3
            else:
                buf.append(_ESCAPES.get(s[i + 1], s[i + 1]))
                i += 2
        elif c == q:
            pieces.append("".join(buf))
            return pieces, i + 1, True
        elif c == "\n" and q != "`":
            pieces.append("".join(buf))
            return pieces, i, False
        elif q == "`" and s.startswith("${", i):
            pieces.append("".join(buf))
            buf = []
            j = _template_expr_end(s, i + 2)
            pieces.append(("expr", s[i + 2:j - 1], i + 2))
            i = j
        else:
            buf.append(c)
            i += 1
    pieces.append("".join(buf))
    return pieces, n, False


def _template_expr_end(s: str, j: int) -> int:
    """Index just past the '}' closing the ${ that ends at s[j]. Iterative, so
    templates nested to any depth cannot exhaust the call stack."""
    n = len(s)
    modes, depths = ["code"], [1]
    while j < n:
        c = s[j]
        if modes[-1] == "code":
            if c in "\"'":
                _, j, _ = _read(s, j)  # plain quotes never recurse
                continue
            if c == "`":
                modes.append("tpl")
            elif c == "{":
                depths[-1] += 1
            elif c == "}":
                depths[-1] -= 1
                if depths[-1] == 0:
                    modes.pop()
                    depths.pop()
                    if not modes:
                        return j + 1
            j += 1
        else:
            if c == "\\":
                j += 2
                continue
            if c == "`":
                modes.pop()
            elif s.startswith("${", j):
                modes.append("code")
                depths.append(1)
                j += 2
                continue
            j += 1
    return n


def read_string(s: str, i: int) -> Tuple[str, int, bool]:
    """(value, end, closed) of the literal at s[i]; each ${...} becomes PH."""
    pieces, end, closed = _read(s, i)
    return "".join(p if isinstance(p, str) else PH for p in pieces), end, closed


def _read_regex(s: str, i: int) -> int:
    j, n, in_class = i + 1, len(s), False
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n":
            return j
        if in_class:
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
        elif c == "/":
            j += 1
            while j < n and (s[j].isalnum() or s[j] in "_$"):
                j += 1
            return j
        j += 1
    return n


def _scan(s: str) -> List[Tuple[str, int, int]]:
    """Spans of string literals, regex literals and comments."""
    spans: List[Tuple[str, int, int]] = []
    i, n, last = 0, len(s), ""
    while i < n:
        c = s[i]
        if c in "\"'`":
            _, end, _ = _read(s, i)
            end = max(end, i + 1)
            spans.append(("str", i, end))
            last, i = '"', end
        elif s.startswith("//", i):
            end = s.find("\n", i)
            end = n if end < 0 else end
            spans.append(("comment", i, end))
            i = end
        elif s.startswith("/*", i):
            end = s.find("*/", i + 2)
            end = n if end < 0 else end + 2
            spans.append(("comment", i, end))
            i = end
        elif c == "/" and (last == "" or last in _REGEX_AFTER_PUNCT or last in _REGEX_AFTER_WORD):
            end = _read_regex(s, i)
            spans.append(("regex", i, end))
            last, i = "a", end
        elif c.isspace():
            i += 1
        elif c.isalnum() or c in "_$":
            m = _WORD.match(s, i)
            last, i = m.group(), m.end()
        else:
            last, i = c, i + 1
    return spans


def strip_comments(s: str) -> str:
    """Remove // and /* */ comments; string and regex literals are kept intact."""
    out, pos = [], 0
    for kind, a, b in _scan(s):
        if kind == "comment":
            out.append(s[pos:a])
            out.append("\n" * s.count("\n", a, b) or " ")
            pos = b
    out.append(s[pos:])
    return "".join(out)


def mask(s: str) -> str:
    """Same length as s, with the insides of string and regex literals (and any
    comments) blanked, so that pattern matching only ever sees code."""
    out = list(s)
    for kind, a, b in _scan(s):
        lo, hi = (a, b) if kind == "comment" else (a + 1, b - 1)
        for k in range(lo, max(lo, hi)):
            out[k] = " "
    return "".join(out)


def _pairs(m: str) -> Dict[int, int]:
    """Matching bracket positions (close -> open) in masked text."""
    stack, pairs = [], {}
    for k, c in enumerate(m):
        if c in "([{":
            stack.append(k)
        elif c in ")]}" and stack:
            pairs[k] = stack.pop()
    return pairs


def _split(m: str, sep: str) -> List[Tuple[int, int]]:
    """Top-level parts of masked text, split on ',' or binary '+'."""
    parts, start, depth, prev = [], 0, 0, ""
    for k, c in enumerate(m):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == sep:
            if sep == ",":
                parts.append((start, k))
                start = k + 1
                continue
            if (m[k + 1:k + 2] not in ("+", "=") and m[k - 1:k] != "+"
                    and prev and (prev.isalnum() or prev in "_$)]\"'`")):
                parts.append((start, k))
                start, prev = k + 1, ""
                continue
        if not c.isspace():
            prev = c
    parts.append((start, len(m)))
    return parts


def _ternary(m: str) -> Optional[Tuple[int, int]]:
    depth, q, nest = 0, -1, 0
    for k, c in enumerate(m):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            if c == "?" and m[k + 1:k + 2] not in ("?", ".") and m[k - 1:k] != "?":
                if q < 0:
                    q = k
                else:
                    nest += 1
            elif c == ":" and q >= 0:
                if nest == 0:
                    return q, k
                nest -= 1
    return None


def _uniq(items: List[str]) -> List[str]:
    return list(dict.fromkeys(items))


def _product(left: List[str], right: List[str]) -> Optional[List[str]]:
    if len(left) * len(right) > MAX_ALTS:
        return None
    return [a + b for a in left for b in right]


# ---------------------------------------------------------------------------
# Resolver

class _Resolver:

    def __init__(self, body: str):
        self.s = body
        self.m = mask(body)
        self._var_cache: Dict[Tuple[int, str], List[str]] = {}
        self._prop_cache: Dict[str, List[str]] = {}
        self._mutation_cache: Dict[str, bool] = {}
        self._build_blocks()
        self._collect()

    # ---- scopes ---------------------------------------------------------
    def _build_blocks(self):
        m = self.m
        parens: Dict[int, int] = {}
        pstack: List[int] = []
        bstack: List[int] = []
        # block: [open, close, parent, is_function, params, iter_source, name, param_paren]
        blocks: List[list] = []
        for hit in re.finditer(r"[(){}]", m):
            k, c = hit.start(), hit.group()
            if c == "(":
                pstack.append(k)
            elif c == ")":
                if pstack:
                    parens[k] = pstack.pop()
            elif c == "{":
                blocks.append([k, len(m), -1, *self._function_header(k, parens)])
                bstack.append(len(blocks) - 1)
            elif bstack:
                blocks[bstack.pop()][1] = k
        # arrow functions with an expression body: (q) => snowflake.execute(...)
        for hit in re.finditer(r"=>(?!\s*\{)", m):
            body = hit.end()
            header = self._function_header(body, parens)
            if header[0]:
                blocks.append([body, self.expr_end(body), -1, *header])
        # nesting: sort by start (outer first on ties) and assign parents
        blocks.sort(key=lambda blk: (blk[0], -blk[1]))
        stack: List[int] = []
        for idx, blk in enumerate(blocks):
            while stack and blocks[stack[-1]][1] < blk[0]:
                stack.pop()
            blk[2] = stack[-1] if stack else -1
            stack.append(idx)
        self.blocks = blocks
        self.opens = [b[0] for b in self.blocks]
        self.paren_close = {o: c for c, o in parens.items()}

    def _function_header(self, brace: int, parens: Dict[int, int]):
        """(is_function, params, iter_source, name, param_paren) for the block
        opening at `brace`. `name` is how the function can be called (function
        f(), f = function(), f = () =>, f: function(), method shorthand f() {});
        `param_paren` is the position of its parameter list's '(' if it has one."""
        m = self.m
        not_function = (False, [], None, None, None)
        j = brace - 1
        while j >= 0 and m[j].isspace():
            j -= 1
        start, params_text, name, param_paren = None, None, None, None
        if j >= 1 and m[j - 1:j + 1] == "=>":
            k = j - 2
            while k >= 0 and m[k].isspace():
                k -= 1
            if k >= 0 and m[k] == ")" and k in parens:
                start, params_text, param_paren = parens[k], m[parens[k] + 1:k], parens[k]
            else:
                w = re.search(rf"({_IDENT})$", m[max(0, k - 200):k + 1])
                if not w:
                    return not_function
                start, params_text = k + 1 - len(w.group(1)), w.group(1)
            bound = re.search(rf"({_IDENT})\s*[:=]\s*(?:async\s+)?$", m[max(0, start - 200):start])
            name = bound.group(1) if bound else None
        elif j >= 0 and m[j] == ")" and j in parens:
            o = parens[j]
            before = m[max(0, o - 200):o]
            w = re.search(rf"({_IDENT})\s*$", before)
            if w and w.group(1) in _CONTROL_WORDS:
                return not_function
            f = re.search(rf"function\s*\*?\s*({_IDENT})?\s*$", before)
            start = o - (len(before) - f.start()) if f else o
            params_text, param_paren = m[o + 1:j], o
            if f and f.group(1):
                name = f.group(1)
            elif f:
                bound = re.search(rf"({_IDENT})\s*[:=]\s*$", m[max(0, start - 200):start])
                name = bound.group(1) if bound else None
            elif w and w.group(1) != "function":
                name = w.group(1)                # method shorthand: name(a) { ... }
        else:
            return not_function
        params = []
        for a, b in _split(params_text, ","):
            p = re.match(rf"\s*(?:\.\.\.)?({_IDENT})", params_text[a:b])
            if p:
                params.append(p.group(1))
        window = max(0, start - 200)
        cb = re.search(rf"({_IDENT}|\])\s*\.\s*(?:forEach|map|filter|some|every)\s*\(\s*$",
                       m[window:start])
        if not cb:
            return True, params, None, name, param_paren
        if cb.group(1) != "]":
            return True, params, (cb.group(1), start), None, param_paren
        close = window + cb.start(1)          # receiver is an array literal: [ ... ]
        depth, k = 0, close
        while k >= 0:
            depth += {"]": 1, "[": -1}.get(m[k], 0)
            if depth == 0:
                return True, params, (self.s[k:close + 1], k), None, param_paren
            k -= 1
        return True, params, None, None, param_paren

    def block_at(self, p: int) -> int:
        b = bisect_right(self.opens, p - 1) - 1
        while b >= 0 and not (self.blocks[b][0] < p <= self.blocks[b][1]):
            b = self.blocks[b][2]
        return b

    def function_of(self, b: int) -> int:
        while b >= 0 and not self.blocks[b][3]:
            b = self.blocks[b][2]
        return b

    def parent(self, b: int) -> int:
        return self.blocks[b][2] if b >= 0 else -1

    def lookup(self, name: str, p: int) -> int:
        scopes = self.decl.get(name)
        b = self.block_at(p)
        if scopes:
            while True:
                if b in scopes:
                    return b
                if b < 0:
                    break
                b = self.parent(b)
        return -1

    # ---- assignments ----------------------------------------------------
    def _decl_scope(self, kind: str, p: int) -> int:
        b = self.block_at(p)
        return self.function_of(b) if kind == "var" else b

    def _implied_kind(self, p: int) -> Optional[str]:
        """For `var a = 1, b = 2`: the declaration keyword that b falls under."""
        seg = self.m[max(0, p - 2000):p]
        cut = max(seg.rfind(";"), seg.rfind("{"), seg.rfind("}"), seg.rfind("("))
        head = re.match(r"\s*(var|let|const)\b", seg[cut + 1:])
        return head.group(1) if head and seg.rstrip().endswith(",") else None

    def expr_end(self, i: int) -> int:
        m, n, depth, last = self.m, len(self.m), 0, ""
        while i < n:
            c = m[i]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if c in ";,":
                    break
                if c == "=" and m[i + 1:i + 2] not in ("=", ">") and m[i - 1:i] not in _ASSIGN_PREV:
                    break  # a = b = ...: the right-hand side belongs to b
                if c == "\n" and last and last not in _CONTINUES_AFTER:
                    j = _WS.match(m, i).end()
                    if not m.startswith(_CONTINUES_BEFORE, j):
                        break
            if not c.isspace():
                last = c
            i += 1
        return i

    def _collect(self):
        s, m = self.s, self.m
        self.decl: Dict[str, Set[int]] = {}
        # (scope, name) -> values; a value is a list of segments (text, pos, kind)
        self.vals: Dict[Tuple[int, str], List[list]] = {}
        self.pushes: Dict[Tuple[int, str], List[Tuple[str, int]]] = {}

        def declare(scope, name):
            self.decl.setdefault(name, set()).add(scope)

        assigns = []
        for hit in _ASSIGN.finditer(m):
            kind = hit.group(1) or self._implied_kind(hit.start())
            assigns.append((hit, kind))
            if kind:
                declare(self._decl_scope(kind, hit.start()), hit.group(2))
        for hit in _DECL_ONLY.finditer(m):
            declare(self._decl_scope(hit.group(1), hit.start()), hit.group(2))
        for_of = []
        for hit in _FOR_OF.finditer(m):
            kind = hit.group(1)
            if kind:
                declare(self._decl_scope(kind, hit.start()), hit.group(2))
            for_of.append(hit)
        for b, blk in enumerate(self.blocks):
            for name in blk[4]:
                declare(b, name)

        # function parameters: the arguments at every call site, the elements of
        # the array a callback iterates over, or unknown
        for b, blk in enumerate(self.blocks):
            params, iter_src, fname, param_paren = blk[4], blk[5], blk[6], blk[7]
            sites = self._call_sites(fname, param_paren) if fname and params else []
            for idx, name in enumerate(params):
                values = self.vals.setdefault((b, name), [])
                if idx == 0 and iter_src:
                    values.append([(iter_src[0], iter_src[1], "iter")])
                elif sites:
                    for args, pos in sites:
                        arg = args[idx] if idx < len(args) else (None, pos)
                        values.append([(arg[0], arg[1], "expr")])
                else:
                    values.append([(None, blk[0], "expr")])

        events = [(hit.start(), "assign", (hit, kind)) for hit, kind in assigns]
        events += [(hit.start(), "for_of", hit) for hit in for_of]
        for pos, what, data in sorted(events, key=lambda e: e[0]):
            if what == "for_of":
                hit = data
                end = self.expr_end(hit.end())
                scope = (self._decl_scope(hit.group(1), pos) if hit.group(1)
                         else self.lookup(hit.group(2), pos))
                self.vals.setdefault((scope, hit.group(2)), []).append(
                    [(s[hit.end():end], hit.end(), "iter")])
                continue
            hit, kind = data
            name, op = hit.group(2), hit.group(3)
            scope = self._decl_scope(kind, pos) if kind else self.lookup(name, pos)
            end = self.expr_end(hit.end())
            text, start = s[hit.end():end], hit.end()
            if op == "=":
                parts = _split(mask(text), "+")
                if len(parts) > 1 and text[parts[0][0]:parts[0][1]].strip() == name:
                    op, cut = "+=", parts[1][0]          # x = x + ...  is  x += ...
                    text, start = text[cut:], start + cut
            history = self.vals.setdefault((scope, name), [])
            seg = (text, start, "expr")
            if op == "+=":
                if history:
                    history[-1] = history[-1] + [seg]
                else:
                    history.append([(None, start, "expr"), seg])
            else:
                history.append([seg])

        for hit in _PUSH.finditer(m):
            close = self.expr_end(hit.end())
            scope = self.lookup(hit.group(1), hit.start())
            self.pushes.setdefault((scope, hit.group(1)), []).append((s[hit.end():close], hit.end()))

    MAX_CALL_SITES = 200

    def _call_sites(self, fname: str, param_paren: Optional[int]):
        """[(args, pos)] for each call of `fname` (also as obj.fname(...)); each
        args entry is (text, position)."""
        s, m, sites = self.s, self.m, []
        for hit in re.finditer(rf"(?<![\w$]){re.escape(fname)}\s*\(", m):
            open_ = hit.end() - 1
            close = self.paren_close.get(open_)
            if open_ == param_paren or close is None:
                continue  # the definition itself, or unbalanced
            inner = s[open_ + 1:close]
            args = [(inner[a:b], open_ + 1 + a) for a, b in _split(mask(inner), ",")]
            if len(args) == 1 and not args[0][0].strip():
                args = []
            sites.append((args, hit.start()))
            if len(sites) >= self.MAX_CALL_SITES:
                return []  # too many to follow: leave the parameters unknown
        return sites

    # ---- evaluation -----------------------------------------------------
    def eval_var(self, name: str, p: int, depth: int, seen: frozenset) -> List[str]:
        key = (self.lookup(name, p), name)
        if key in seen or depth > MAX_DEPTH:
            return [PH]
        if key in self._var_cache:
            return self._var_cache[key]
        values = self.vals.get(key)
        if not values:
            return [PH]
        out: List[str] = []
        for value in values:
            alts: Optional[List[str]] = [""]
            concat = len(value) > 1
            for text, pos, kind in value:
                if text is None:
                    seg_alts = [PH]
                elif kind == "iter":
                    seg_alts = self.eval_elements(text, pos, depth + 1, seen | {key})
                else:
                    seg_alts = self.eval_expr(text, pos, depth + 1, seen | {key}, concat)
                alts = _product(alts, seg_alts)
                if alts is None:
                    alts = [PH]
                    break
            out.extend(alts)
        out = _uniq(out) if len(out) <= MAX_ALTS else [PH]
        if not seen:
            self._var_cache[key] = out
        return out

    def eval_elements(self, text: str, p: int, depth: int, seen: frozenset) -> List[str]:
        """Possible elements of the array expression `text`."""
        t = text.strip()
        if depth > MAX_DEPTH or not t:
            return [PH]
        if t.startswith("[") and _pairs(mask(t)).get(len(t) - 1) == 0:
            inner, out = t[1:-1], []
            for a, b in _split(mask(inner), ","):
                if inner[a:b].strip():
                    out.extend(self.eval_expr(inner[a:b], p, depth + 1, seen))
            return _uniq(out) or [PH]
        if not _FULL_IDENT.match(t):
            return [PH]
        key = (self.lookup(t, p), t)
        if key in seen:
            return [PH]
        out = []
        for value in self.vals.get(key, []):
            text0, pos0, kind0 = value[0]
            if len(value) == 1 and text0 is not None and kind0 == "expr":
                out.extend(self.eval_elements(text0, pos0, depth + 1, seen | {key}))
            else:
                out.append(PH)
        for args, pos in self.pushes.get(key, []):
            for a, b in _split(mask(args), ","):
                if args[a:b].strip():
                    out.extend(self.eval_expr(args[a:b], pos, depth + 1, seen | {key}))
        return _uniq(out) if out and len(out) <= MAX_ALTS else [PH]

    def eval_property(self, prop: str, depth: int, seen: frozenset) -> List[str]:
        """Every value given to `prop` in an object literal or by `x.prop = ...`."""
        if prop in self._prop_cache:
            return self._prop_cache[prop]
        if depth > MAX_DEPTH:
            return [PH]
        out: List[str] = []
        key = re.compile(rf"([{{,]\s*)([\"']?){re.escape(prop)}\2\s*:\s*")
        for hit in key.finditer(self.s):
            if self.m[hit.start()] != self.s[hit.start()]:
                continue  # the { or , is inside a string
            end = self.expr_end(hit.end())
            out.extend(self.eval_expr(self.s[hit.end():end], hit.end(), depth + 1, seen))
        for hit in re.finditer(rf"\.\s*{re.escape(prop)}\s*=(?![=>])", self.m):
            end = self.expr_end(hit.end())
            out.extend(self.eval_expr(self.s[hit.end():end], hit.end(), depth + 1, seen))
        for hit in re.finditer(rf"\[\s*([\"'`]){re.escape(prop)}\1\s*\]\s*=(?![=>])", self.s):
            if self.m[hit.start()] != "[":
                continue  # inside a string
            end = self.expr_end(hit.end())
            out.extend(self.eval_expr(self.s[hit.end():end], hit.end(), depth + 1, seen))
        out = _uniq(out) if out and len(out) <= MAX_ALTS else [PH]
        self._prop_cache[prop] = out
        return out

    def eval_expr(self, text: str, p: int, depth: int, seen: frozenset, concat: bool = False) -> List[str]:
        t = text.strip()
        if not t or depth > MAX_DEPTH:
            return [PH]
        mt = mask(t)
        tern = _ternary(mt)
        if tern:
            q, c = tern
            return _uniq(self.eval_expr(t[q + 1:c], p, depth + 1, seen, concat)
                         + self.eval_expr(t[c + 1:], p, depth + 1, seen, concat))
        parts = _split(mt, "+")
        concat = concat or len(parts) > 1
        alts: Optional[List[str]] = [""]
        for a, b in parts:
            alts = _product(alts, self.eval_operand(t[a:b].strip(), p, depth + 1, seen, concat))
            if alts is None:
                return [PH]
        return _uniq(alts)

    def eval_operand(self, op: str, p: int, depth: int, seen: frozenset, concat: bool) -> List[str]:
        if not op or depth > MAX_DEPTH:
            return [PH]
        if op[0] in "\"'`":
            pieces, end, closed = _read(op, 0)
            if closed and end == len(op):
                alts: Optional[List[str]] = [""]
                for piece in pieces:
                    if isinstance(piece, str):
                        piece_alts = [piece]
                    else:
                        piece_alts = [DYN + v for v in self.eval_expr(piece[1], p, depth + 1, seen)]
                    alts = _product(alts, piece_alts)
                    if alts is None:
                        return [PH]
                return alts
            return [PH]
        mo = mask(op)
        pairs = _pairs(mo)
        last = len(op) - 1
        if op[-1] == ")" and pairs.get(last) == 0:
            return self.eval_expr(op[1:-1], p, depth + 1, seen, concat)
        result = self._eval_postfix(op, mo, pairs, p, depth, seen)
        return [DYN + v for v in result] if concat else result

    def _eval_postfix(self, op, mo, pairs, p, depth, seen) -> List[str]:
        last = len(op) - 1
        if _FULL_IDENT.match(op):
            return self.eval_var(op, p, depth + 1, seen)
        if op[-1] == "]" and last in pairs and pairs[last] > 0:
            return self.eval_elements(op[:pairs[last]], p, depth + 1, seen) \
                if _FULL_IDENT.match(op[:pairs[last]].strip()) or op[:pairs[last]].strip().startswith("[") \
                else [PH]
        if op[-1] == ")" and last in pairs:
            o = pairs[last]
            meth = re.search(rf"\.\s*({_IDENT})\s*$", mo[:o])
            if not meth:
                return [PH]
            base = op[:meth.start()].strip()
            args = op[o + 1:last]
            return self._apply_method(base, meth.group(1), args, p, depth, seen)
        prop = re.search(rf"\.\s*({_IDENT})$", mo)
        if prop and op[:prop.start()].strip():
            if prop.group(1) == "length":
                return [PH]
            own = self.eval_property_of(op[:prop.start()], prop.group(1), p, depth + 1, seen)
            return own if own is not None else self.eval_property(prop.group(1), depth + 1, seen)
        return [PH]

    # ---- objects ----------------------------------------------------------
    def eval_property_of(self, base: str, prop: str, p: int, depth: int, seen: frozenset):
        """Values of `base.prop` when `base` can only be known object literals;
        None when that is not certain (the caller then uses every `prop:` value)."""
        if (re.search(rf"\.\s*{re.escape(prop)}\s*=(?![=>])", self.m)
                or re.search(rf"\[\s*[\"'`]{re.escape(prop)}[\"'`]\s*\]\s*=(?![=>])", self.s)):
            return None  # assigned somewhere: the object may change after creation
        objects = self._objects(base, p, depth + 1, seen)
        if not objects:
            return None
        out: List[str] = []
        for literal, pos in objects:
            values = self._own_property(literal, pos, prop, depth + 1, seen)
            if values is None:
                return None
            out.extend(values)
        return _uniq(out) if out and len(out) <= MAX_ALTS else [PH]

    def _own_property(self, literal: str, p: int, prop: str, depth: int, seen: frozenset):
        """Values of `prop` in the object literal `{...}`: [PH] if it has no such
        key, None if the literal has keys we cannot read (spread, computed)."""
        inner = literal[1:-1]
        found = None
        for a, b in _split(mask(inner), ","):
            part = inner[a:b].strip()
            if not part:
                continue
            if part.startswith("...") or part.startswith("["):
                return None
            key = re.match(rf"([\"']?)({_IDENT})\1\s*:", part)
            if key:
                if key.group(2) == prop:
                    found = self.eval_expr(part[key.end():], p, depth + 1, seen)
            elif _FULL_IDENT.match(part):
                if part == prop:
                    found = self.eval_var(prop, p, depth + 1, seen)   # shorthand {sql}
            elif re.match(rf"(?:async\s+|get\s+|set\s+)?\*?\s*{re.escape(prop)}\s*\(", part):
                return None  # a method named prop
        return found if found is not None else [PH]

    def _objects(self, text: str, p: int, depth: int, seen: frozenset):
        """[(object literal, position)] that the expression `text` can be, or
        None if any possibility is not a known object literal."""
        t = text.strip()
        if not t or depth > MAX_DEPTH:
            return None
        mt = mask(t)
        last = len(t) - 1
        pairs = _pairs(mt)
        if t[0] == "{" and pairs.get(last) == 0:
            return [(t, p)]
        if t[0] == "(" and pairs.get(last) == 0:
            return self._objects(t[1:-1], p, depth + 1, seen)
        if _FULL_IDENT.match(t):
            key = (self.lookup(t, p), t)
            if key in seen or key in self.pushes:
                return None
            values = self.vals.get(key)
            if not values:
                return None
            out = []
            for value in values:
                if len(value) != 1 or value[0][0] is None:
                    return None
                text0, pos0, kind0 = value[0]
                got = (self._element_objects(text0, pos0, depth + 1, seen | {key}) if kind0 == "iter"
                       else self._objects(text0, pos0, depth + 1, seen | {key}))
                if got is None:
                    return None
                out.extend(got)
            return out or None
        if t[-1] == "]" and pairs.get(last, 0) > 0:
            return self._element_objects(t[:pairs[last]], p, depth + 1, seen)
        return None

    def _mutated(self, name: str) -> bool:
        """`name` gains elements other than by push or plain assignment
        (xs[i] = ..., unshift, splice, fill, ...): its contents are not known."""
        if name not in self._mutation_cache:
            n = re.escape(name)
            self._mutation_cache[name] = bool(re.search(
                rf"(?<![\w$.]){n}\s*(?:\[[^\]]*\]\s*=(?![=>])|\.\s*(?:unshift|splice|fill|copyWithin|set)\s*\()",
                self.m))
        return self._mutation_cache[name]

    def _element_objects(self, text: str, p: int, depth: int, seen: frozenset):
        """Object literals the elements of the array expression `text` can be."""
        t = text.strip()
        if not t or depth > MAX_DEPTH:
            return None
        out = []
        if t[0] == "[" and _pairs(mask(t)).get(len(t) - 1) == 0:
            inner = t[1:-1]
            for a, b in _split(mask(inner), ","):
                if inner[a:b].strip():
                    got = self._objects(inner[a:b], p, depth + 1, seen)
                    if got is None:
                        return None
                    out.extend(got)
            return out  # [] is a known empty array; pushes may fill it
        if not _FULL_IDENT.match(t):
            return None
        key = (self.lookup(t, p), t)
        if key in seen or self._mutated(t):
            return None
        for value in self.vals.get(key, []):
            if len(value) != 1 or value[0][0] is None or value[0][2] != "expr":
                return None
            got = self._element_objects(value[0][0], value[0][1], depth + 1, seen | {key})
            if got is None:
                return None
            out.extend(got)
        for args, pos in self.pushes.get(key, []):
            for a, b in _split(mask(args), ","):
                if args[a:b].strip():
                    got = self._objects(args[a:b], pos, depth + 1, seen | {key})
                    if got is None:
                        return None
                    out.extend(got)
        return out or None

    def _apply_method(self, base, name, args, p, depth, seen) -> List[str]:
        if not base:
            return [PH]
        base_alts = self.eval_operand(base, p, depth + 1, seen, False)
        arg_parts = [args[a:b] for a, b in _split(mask(args), ",") if args[a:b].strip()]
        if name in _CASE_METHODS and not arg_parts:
            fn = _CASE_METHODS[name]
            return [PH.join(fn(x) for x in v.split(PH)) for v in base_alts]
        if name == "trim" and not arg_parts:
            return [v.strip() for v in base_alts]
        if name == "toString" and not arg_parts:
            return base_alts
        if name == "concat":
            alts: Optional[List[str]] = base_alts
            for a in arg_parts:
                alts = _product(alts, self.eval_expr(a, p, depth + 1, seen))
                if alts is None:
                    return [PH]
            return alts
        if name in ("replace", "replaceAll") and len(arg_parts) == 2:
            old = self.eval_expr(arg_parts[0], p, depth + 1, seen)
            new = self.eval_expr(arg_parts[1], p, depth + 1, seen)
            if (len(old) == 1 and len(new) == 1 and old[0]
                    and PH not in old[0] + new[0] and DYN not in old[0] + new[0]):
                count = 1 if name == "replace" else -1
                return [v.replace(old[0], new[0], count) for v in base_alts]
        return [PH]

    # ---- sqlText sites --------------------------------------------------
    def statements(self) -> List[str]:
        s, m = self.s, self.m
        out: List[str] = []
        for hit in _SQLTEXT_KEY.finditer(s):
            if m[hit.start()] != s[hit.start()]:
                continue  # inside a string literal
            end = self.expr_end(hit.end())
            out.extend(self.eval_expr(s[hit.end():end], hit.end(), 0, frozenset()))
        for hit in _SHORTHAND.finditer(m):
            out.extend(self.eval_var("sqlText", hit.end(), 0, frozenset()))
        return _uniq(out)


def resolve(body: str) -> List[str]:
    """Every SQL statement the JS body may pass to sqlText, with PH for unknown
    parts and DYN before runtime-built parts."""
    if len(body) > MAX_BODY:
        return [PH] if "sqlText" in body else []
    return _Resolver(strip_comments(body)).statements()
