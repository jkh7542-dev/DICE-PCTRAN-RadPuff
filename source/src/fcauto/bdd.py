# -*- coding: utf-8 -*-
"""A small ROBDD (reduced ordered binary decision diagram).

- Variables are ordered by integer (smaller = higher). Node 0 = false, 1 = true.
- AND/OR/NOT are computed only once (memo).
- Probabilities are computed bottom-up, assuming independent basic events. If the probabilities are numpy arrays,
  all samples are computed at once (Monte Carlo uncertainty propagation).
"""
import sys

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))

FALSE, TRUE = 0, 1
_TERM_VAR = 1 << 30


class BDD:
    def __init__(self):
        self.var = [_TERM_VAR, _TERM_VAR]
        self.lo = [0, 1]
        self.hi = [0, 1]
        self.unique = {}
        self.memo_and = {}
        self.memo_or = {}
        self.memo_not = {}

    # ---------------------------------------------------- nodes
    def mk(self, v, l, h):
        if l == h:
            return l
        key = (v, l, h)
        n = self.unique.get(key)
        if n is None:
            n = len(self.var)
            self.var.append(v)
            self.lo.append(l)
            self.hi.append(h)
            self.unique[key] = n
        return n

    def lit(self, v, positive=True):
        return self.mk(v, FALSE, TRUE) if positive else self.mk(v, TRUE, FALSE)

    # ---------------------------------------------------- operations
    def NOT(self, a):
        if a <= 1:
            return 1 - a
        r = self.memo_not.get(a)
        if r is None:
            r = self.mk(self.var[a], self.NOT(self.lo[a]), self.NOT(self.hi[a]))
            self.memo_not[a] = r
        return r

    def AND(self, a, b):
        if a == FALSE or b == FALSE:
            return FALSE
        if a == TRUE:
            return b
        if b == TRUE or a == b:
            return a
        if a > b:
            a, b = b, a
        key = (a, b)
        r = self.memo_and.get(key)
        if r is not None:
            return r
        va, vb = self.var[a], self.var[b]
        if va == vb:
            r = self.mk(va, self.AND(self.lo[a], self.lo[b]), self.AND(self.hi[a], self.hi[b]))
        elif va < vb:
            r = self.mk(va, self.AND(self.lo[a], b), self.AND(self.hi[a], b))
        else:
            r = self.mk(vb, self.AND(a, self.lo[b]), self.AND(a, self.hi[b]))
        self.memo_and[key] = r
        return r

    def OR(self, a, b):
        if a == TRUE or b == TRUE:
            return TRUE
        if a == FALSE:
            return b
        if b == FALSE or a == b:
            return a
        if a > b:
            a, b = b, a
        key = (a, b)
        r = self.memo_or.get(key)
        if r is not None:
            return r
        va, vb = self.var[a], self.var[b]
        if va == vb:
            r = self.mk(va, self.OR(self.lo[a], self.lo[b]), self.OR(self.hi[a], self.hi[b]))
        elif va < vb:
            r = self.mk(va, self.OR(self.lo[a], b), self.OR(self.hi[a], b))
        else:
            r = self.mk(vb, self.OR(a, self.lo[b]), self.OR(a, self.hi[b]))
        self.memo_or[key] = r
        return r

    def AND_all(self, items):
        r = TRUE
        for x in items:
            r = self.AND(r, x)
            if r == FALSE:
                break
        return r

    def OR_all(self, items):
        # combining operands of similar size keeps the intermediate BDDs smaller
        items = list(items)
        if not items:
            return FALSE
        while len(items) > 1:
            nxt = []
            for i in range(0, len(items), 2):
                nxt.append(self.OR(items[i], items[i + 1]) if i + 1 < len(items) else items[i])
            items = nxt
        return items[0]

    # ---------------------------------------------------- probability
    def prob(self, root, p, cache=None):
        """p: variable number -> probability (float or numpy array). A cache is reused when several roots are computed with the same p."""
        if cache is None:
            cache = {}
        if root in cache:
            return cache[root]
        # bottom-up, iterative (stack)
        stack = [root]
        while stack:
            n = stack[-1]
            if n in cache:
                stack.pop()
                continue
            if n == FALSE:
                cache[n] = 0.0
                stack.pop()
                continue
            if n == TRUE:
                cache[n] = 1.0
                stack.pop()
                continue
            l, h = self.lo[n], self.hi[n]
            pend = [c for c in (l, h) if c not in cache]
            if pend:
                stack.extend(pend)
                continue
            pv = p[self.var[n]]
            cache[n] = cache[l] * (1.0 - pv) + cache[h] * pv
            stack.pop()
        return cache[root]

    def size(self, root):
        seen, st = set(), [root]
        while st:
            n = st.pop()
            if n <= 1 or n in seen:
                continue
            seen.add(n)
            st.append(self.lo[n])
            st.append(self.hi[n])
        return len(seen)
