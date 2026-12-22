"""Static scanner primitives shared by `vernacular.audit` and `lab/viability/v6/v6.py`.

STATIC ONLY. Nothing here imports, installs, builds or executes code from a scanned repository. The only
operations are git plumbing reads (log / ls-tree / cat-file / blame / rev-parse / diff-tree) and parsing file
text with the standard-library `ast` and `tokenize` modules.

The functions below were moved out of V6 (lab/viability/v6/v6.py) unchanged in behaviour so that V6 stays
reproducible; v6.py now imports them from here.
"""
import ast
import collections
import hashlib
import io
import keyword
import math
import os
import re
import subprocess
import tokenize
import warnings
from difflib import SequenceMatcher

# ---------------------------------------------------------------- agent identity
AGENT_NAME = re.compile(
    r"(copilot|devin-ai-integration|claude\[bot\]|^claude$|cursor\[bot\]|cursoragent|cursor agent|"
    r"google-labs-jules|jules|chatgpt-codex|codex|openhands|sweep-ai|aider|amazon-q|gemini-code-assist|"
    r"coderabbit|codegen-sh|sourcery-ai\[bot\]|qodo)", re.I)
AGENT_TRAILER = re.compile(
    r"^co-authored-by:.*(copilot|devin|claude|anthropic|cursor|jules|codex|openai|openhands|aider|gemini|"
    r"codegen|amazon q)", re.I | re.M)
AGENT_BODY = re.compile(r"(generated with \[?claude code|generated with claude|🤖 generated|devin run|"
                        r"app\.devin\.ai|created by devin|link to devin|cursor\.com/agents|"
                        r"chatgpt\.com/codex|jules\.google)", re.I)
AGENT_BRANCH = re.compile(r"from [^\s/]+/(devin|copilot|claude|cursor|codex|jules|openhands)[/-]", re.I)
BOT_NONAGENT = re.compile(r"(dependabot|renovate|github-actions|pre-commit-ci|mergify|semantic-release|"
                          r"allcontributors|snyk|imgbot|octo-sts|release-please)", re.I)


def agent_of(an, ae, cn, ce, msg):
    """Return agent label or '' for human; 'bot' for non-agent automation."""
    for s in (an, ae):
        m = AGENT_NAME.search(s or "")
        if m:
            return m.group(1).lower()
    m = AGENT_TRAILER.search(msg)
    if m:
        return "trailer:" + m.group(1).lower()
    m = AGENT_BODY.search(msg)
    if m:
        return "body"
    m = AGENT_BRANCH.search(msg)
    if m:
        return "branch:" + m.group(1).lower()
    if BOT_NONAGENT.search(an or "") or (an or "").endswith("[bot]"):
        return "bot"
    return ""


_FAMILY = [
    ("Claude", re.compile(r"claude|anthropic", re.I)),
    ("Copilot", re.compile(r"copilot", re.I)),
    ("Devin", re.compile(r"devin", re.I)),
    ("Cursor", re.compile(r"cursor", re.I)),
    ("Codex", re.compile(r"codex|openai|chatgpt", re.I)),
    ("Jules", re.compile(r"jules", re.I)),
    ("Gemini", re.compile(r"gemini", re.I)),
    ("OpenHands", re.compile(r"openhands", re.I)),
    ("Aider", re.compile(r"aider", re.I)),
    ("Amazon Q", re.compile(r"amazon[- ]q", re.I)),
    ("Codegen", re.compile(r"codegen", re.I)),
]


def agent_family(label, msg=""):
    """Map an `agent_of` label (plus the message, for 'body' labels) to a product family name."""
    if not label or label == "bot":
        return ""
    probe = label
    probes = [label]
    if label == "body":
        m = AGENT_BODY.search(msg or "")
        if m:
            s = msg.rfind("\n", 0, m.start()) + 1
            e = msg.find("\n", m.end())
            probes = [msg[s:e if e >= 0 else len(msg)], msg]
    for probe in probes:
        for fam, rx in _FAMILY:
            if rx.search(probe):
                return fam
    return "Other agent"


# ---------------------------------------------------------------- git plumbing (read-only)
GIT_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*"]
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}


def git(repo, *args, check=True, text=True):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=text,
                       errors="replace" if text else None, env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                                                               "GIT_NO_LAZY_FETCH": "1"})
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {r.stderr[:300]}")
    return r.stdout


SEP = "\x1e"
FS = "\x1f"


def commits(repo, since, rev="HEAD", first_parent=False, git_fn=None):
    """All commits reachable from `rev` since `since` with agent labels (git log, metadata only)."""
    g = git_fn or git
    fmt = FS.join(["%H", "%P", "%an", "%ae", "%cn", "%ce", "%cI", "%B"]) + SEP
    args = ["log", f"--since={since}", f"--format={fmt}", rev]
    if first_parent:
        args.insert(1, "--first-parent")
    out = g(repo, *args)
    res = []
    for rec in out.split(SEP):
        rec = rec.strip("\n")
        if not rec:
            continue
        p = rec.split(FS)
        if len(p) < 8:
            continue
        res.append(dict(sha=p[0], parents=p[1].split(), an=p[2], ae=p[3], cn=p[4], ce=p[5], date=p[6], msg=p[7],
                        agent=agent_of(p[2], p[3], p[4], p[5], p[7])))
    return res


class Cat:
    """persistent `git cat-file --batch` reader (read-only)."""

    def __init__(self, repo, pre=()):
        self.p = subprocess.Popen(["git", *pre, "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
        # objects actually present locally (blobs > 1MB were filtered at clone time)
        r = subprocess.run(["git", *pre, "-C", repo, "cat-file", "--batch-all-objects", "--unordered",
                            "--batch-check=%(objectname)"], capture_output=True, text=True,
                           env={**os.environ, **GIT_ENV})
        self.present = set(r.stdout.split())

    def get(self, obj):
        if obj not in self.present:
            return None
        self.p.stdin.write((obj + "\n").encode())
        self.p.stdin.flush()
        hdr = self.p.stdout.readline().decode()
        if hdr.endswith("missing\n") or not hdr.strip():
            return None
        size = int(hdr.split()[2])
        data = self.p.stdout.read(size)
        self.p.stdout.read(1)
        return data.decode("utf-8", "replace")

    def close(self):
        self.p.stdin.close()
        self.p.wait()


# ---------------------------------------------------------------- function extraction
TEST_PATH = re.compile(r"(^|/)(tests?|testing|test_utils|e2e|integration_tests|unit_tests|fixtures|mock_server|"
                       r"migrations|alembic/versions|versions|vendor|vendored|_vendor|third_party|site-packages|"
                       r"node_modules|examples?|docs|benchmarks?)(/|$)|(^|/)(test_[^/]*|[^/]*_test|conftest|"
                       r"setup)\.py$", re.I)
MIN_TOKENS = 50
SKETCH_K = 24
SHINGLE = 5
GROUP_THR = 0.8          # calibrated in V6 on lab/viability/v6/data/calib_labels.tsv


def _strip_doc(node):
    b = node.body
    if b and isinstance(b[0], ast.Expr) and isinstance(getattr(b[0], "value", None), ast.Constant) \
            and isinstance(b[0].value.value, str):
        node.body = b[1:] or [ast.Pass()]
    return node


def functions(src, path=""):
    """yield dicts for top-level functions and class methods (not nested defs)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")      # SyntaxWarnings from the scanned code's string escapes
            tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    res = []
    seen = {}

    def visit(body, prefix, in_test_cls):
        for n in body:
            if isinstance(n, ast.ClassDef):
                visit(n.body, prefix + n.name + ".", in_test_cls or n.name.startswith("Test"))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if in_test_cls or n.name.startswith("test_"):
                    continue
                q = prefix + n.name
                for d in n.decorator_list:  # property setter/deleter share the getter's name
                    if isinstance(d, ast.Attribute) and d.attr in ("setter", "deleter"):
                        q += "@" + d.attr
                seen[q] = seen.get(q, 0) + 1
                if seen[q] > 1:  # redefinitions / overloads
                    q += f"#{seen[q]}"
                start = min([n.lineno] + [d.lineno for d in n.decorator_list])
                end = n.end_lineno
                # unparse a docstring-, decorator- and name-stripped view of the node. Done in place and restored
                # (same text as unparsing a deep copy, without the copy cost).
                saved = (n.body, n.decorator_list, n.name)
                try:
                    _strip_doc(n)
                    n.decorator_list = []
                    n.name = "_f"
                    text = ast.unparse(n)
                except Exception:  # noqa
                    continue
                finally:
                    n.body, n.decorator_list, n.name = saved
                res.append(dict(path=path, q=q, start=start, end=end, text=text))
    try:
        visit(tree.body, "", False)
    except RecursionError:
        return res
    return res


def toks(text):
    out = []
    try:
        for t in tokenize.generate_tokens(io.StringIO(text).readline):
            if t.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
                          tokenize.ENDMARKER):
                if t.type in (tokenize.INDENT, tokenize.DEDENT):
                    out.append("<I>" if t.type == tokenize.INDENT else "<D>")
                continue
            out.append(t.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return text.split()
    return out


def norm_toks(ts):
    o = []
    for t in ts:
        if t and (t[0].isalpha() or t[0] == "_") and not keyword.iskeyword(t) and t not in ("self", "cls", "None",
                                                                                           "True", "False"):
            o.append("ID")
        elif t and (t[0] in "\"'" or t[:2].lower() in ("f'", 'f"', "b'", 'b"', "r'", 'r"')):
            o.append("STR")
        elif t and t[0].isdigit():
            o.append("NUM")
        else:
            o.append(t)
    return o


def h32(s):
    return int(hashlib.blake2b(s.encode(), digest_size=4).hexdigest(), 16)


def sketch(ts):
    sh = {h32("\x00".join(ts[i:i + SHINGLE])) for i in range(max(1, len(ts) - SHINGLE + 1))}
    return sorted(sh)[:SKETCH_K]


def ratio(a, b):
    if not a or not b:
        return 0.0
    la, lb = len(a), len(b)
    if 2 * min(la, lb) / (la + lb) < 0.5:
        return 2 * min(la, lb) / (la + lb)
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


# ---------------------------------------------------------------- index + clone groups
def build_index(repo, rev, is_excluded, cat=None, git_fn=None):
    """Function index of every non-excluded .py blob in `rev` (no checkout; blobs read via cat-file)."""
    g = git_fn or git
    head = g(repo, "rev-parse", rev).strip()
    ls = g(repo, "ls-tree", "-r", head)
    own = cat is None
    cat = cat or Cat(repo)
    funcs = []
    nfiles = nloc = 0
    for line in ls.splitlines():
        meta, path = line.split("\t", 1)
        mode, typ, obj = meta.split()
        if typ != "blob" or not path.endswith(".py") or is_excluded(path):
            continue
        src = cat.get(obj)
        if src is None:
            continue
        nfiles += 1
        nloc += src.count("\n")
        for f in functions(src, path):
            t = toks(f["text"])
            f["ntok"] = len(t)
            if len(t) < MIN_TOKENS:
                f["toks"] = None
            else:
                f["toks"] = t
                f["sk"] = sketch(t)
            del f["text"]
            funcs.append(f)
    if own:
        cat.close()
    idx = dict(head=head, funcs=funcs, nfiles=nfiles, nloc=nloc)
    # inverted index on sketch values
    inv = collections.defaultdict(list)
    for i, f in enumerate(funcs):
        if f["toks"]:
            for v in f["sk"]:
                inv[v].append(i)
    idx["inv"] = {k: v for k, v in inv.items() if len(v) <= 400}
    return idx


def query(idx, ts, min_shared=3, thr=0.6, exclude=None):
    sk = sketch(ts)
    c = collections.Counter()
    for v in sk:
        for i in idx["inv"].get(v, ()):
            c[i] += 1
    res = []
    for i, n in c.items():
        if n < min_shared or i == exclude:
            continue
        r = ratio(ts, idx["funcs"][i]["toks"])
        if r >= thr:
            res.append((i, r))
    return sorted(res, key=lambda x: -x[1])


def index_edges(idx, thr=0.6):
    """All unordered (i, j, similarity) pairs with similarity >= thr (V6 `cmd_index`)."""
    funcs = idx["funcs"]
    edges = []
    seen = set()
    for i, f in enumerate(funcs):
        if not f["toks"]:
            continue
        for j, r in query(idx, f["toks"], thr=thr, exclude=i):
            if (j, i) in seen:
                continue
            seen.add((i, j))
            edges.append((i, j, round(r, 3)))
    return edges


def components(edges, thr=GROUP_THR):
    """Connected components (size > 1) over edges with similarity >= thr (V6 `groups_of`)."""
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x
    for i, j, r in edges:
        if r >= thr:
            a, b = find(i), find(j)
            if a != b:
                parent[a] = b
    comp = collections.defaultdict(list)
    for x in list(parent):
        comp[find(x)].append(x)
    for i, j, r in edges:
        if r >= thr:
            for x in (i, j):
                if x not in parent:
                    comp[find(x)].append(x)
    gs = [sorted(set(v)) for v in comp.values()]
    return [g for g in gs if len(g) > 1]


# ---------------------------------------------------------------- statistics
def _binom_cdf(k, n, p):
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, k + 1))


def cp_ci(k, n, a=0.05):
    """exact Clopper-Pearson interval."""
    if n == 0:
        return (0.0, 1.0)

    def solve(f, lo=0.0, hi=1.0):
        for _ in range(80):
            m = (lo + hi) / 2
            if f(m):
                hi = m
            else:
                lo = m
        return (lo + hi) / 2
    lo = 0.0 if k == 0 else solve(lambda p: 1 - _binom_cdf(k - 1, n, p) >= a / 2)
    hi = 1.0 if k == n else solve(lambda p: _binom_cdf(k, n, p) <= a / 2)
    return lo, hi


class Trees:
    """Function lookup at arbitrary revisions: funcs(rev, path) -> {qualname: dict(toks, start, end, ...)}."""

    def __init__(self, repo, pre=()):
        self.repo = repo
        self.pre = list(pre)
        self.cat = Cat(self.repo, pre=self.pre)
        self.fcache = {}
        self.bcache = {}

    def blob_id(self, rev, path):
        if "\n" in path:
            return None
        # resolve the blob id without touching the blob (blobs > 1MB are absent locally)
        r = subprocess.run(["git", *self.pre, "-C", self.repo, "ls-tree", rev, "--", path], capture_output=True,
                           env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
        f = r.stdout.decode("utf-8", "replace").split()
        if r.returncode != 0 or len(f) < 4 or f[1] != "blob":
            return None
        return f[2]

    def src(self, rev, path):
        b = self.blob_id(rev, path)
        return None if b is None else self.cat.get(b)

    def funcs(self, rev, path):
        """{qualname: function dict with toks} for `path` at `rev`; parsed once per distinct blob."""
        k = (rev, path)
        if k not in self.fcache:
            b = self.blob_id(rev, path)
            bk = (b, path)
            if bk not in self.bcache:
                s = None if b is None else self.cat.get(b)
                fs = {}
                if s is not None:
                    for f in functions(s, path):
                        f["toks"] = toks(f["text"])
                        fs[f["q"]] = f
                if len(self.bcache) > 3000:
                    self.bcache.clear()
                self.bcache[bk] = fs
            if len(self.fcache) > 20000:
                self.fcache.clear()
            self.fcache[k] = self.bcache[bk]
        return self.fcache[k]

    def close(self):
        self.cat.close()
