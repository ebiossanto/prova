"""Gera certificados Lean 4 (Fase 9, M9.1-M9.5) a partir das obrigações de provac.check.

Dois níveis de certificado (o nível está marcado no comentário de cada teorema):

* ``LIA`` — a obrigação foi reduzida por ``provac.linarith._reduce_ext`` (o mesmo
  código que a prova em Python) a uma implicação de aritmética linear inteira
  pura, e o kernel do Lean checa essa implicação com ``omega``. A redução
  array/``occ``/``forall`` -> LIA é feita em Python (código confiável do
  provador); o certificado cobre o núcleo LIA resultante, não a redução.
* ``total`` — a obrigação original foi traduzida termo a termo (``select``/
  ``store`` -> ``Prova.select``/``Prova.store``, ``occ`` -> ``Prova.occStore``,
  ``forall`` limitado -> ``∀``) e a prova usa os lemas de ``lean/Prova/SortPerm.lean``
  (McCarthy, ``occ_swap_preserved``) + ``omega``. O kernel checa a obrigação
  original, sem redução intermediária.

Nenhum certificado contém ``sorry`` ou ``axiom`` (garantido por teste em
``tests/test_certificates.py``).
"""
import os
import re
import shutil
import subprocess

from . import linarith
from .smt import expand_occ

MOD64 = 18446744073709551616
BIT_FNS = {"bit_and": "bit_and_fn", "bit_or": "bit_or_fn", "bit_xor": "bit_xor_fn",
           "shl": "shl_fn", "shr": "shr_fn"}


class Unsupported(Exception):
    """A obrigação não é traduzível para Lean neste nível."""


def sanitize(name):
    """Nome interno (com '!') -> identificador Lean válido."""
    return re.sub(r"[^A-Za-z0-9_]", "_", str(name).replace("!", "_"))


def _is_compound(t):
    return isinstance(t, tuple)


def _par(s):
    return f"({s})"


# ---------------------------------------------------------------------------
# Coleta de variáveis
# ---------------------------------------------------------------------------

def _innermost_base(arr):
    while isinstance(arr, tuple):
        arr = arr[1]
    return arr


def _collect(t, scalars, arrs, occs, bitfns, bound=frozenset()):
    """Preenche os conjuntos: escalares livres, bases de array *usadas* em
    select/store (ou como argumento de occStore), funções occ, funções bit.

    Um array que aparece só como base de (occ A v) NÃO entra em `arrs`: a
    tradução Lean usa só a variável-função occ_A, e o binder do array seria
    flagged como não usado pelo linter.
    """
    if isinstance(t, int):
        return
    if isinstance(t, str):
        if t not in bound:
            scalars.add(t)
        return
    op = t[0]
    if op in ("select", "store", "store_arr"):
        if isinstance(t[1], str):
            arrs.add(t[1])
        else:
            _collect(t[1], scalars, arrs, occs, bitfns, bound)
        for x in t[2:]:
            _collect(x, scalars, arrs, occs, bitfns, bound)
        return
    if op in ("occ", "occ_base"):
        if isinstance(t[1], str):
            occs.add(t[1])
        else:
            _collect(t[1], scalars, arrs, occs, bitfns, bound)
            occs.add(_innermost_base(t[1]))
        _collect(t[2], scalars, arrs, occs, bitfns, bound)
        return
    if op == "forall" and len(t) == 5:
        _, var, lo, hi, body = t
        _collect(lo, scalars, arrs, occs, bitfns, bound)
        _collect(hi, scalars, arrs, occs, bitfns, bound)
        _collect(body, scalars, arrs, occs, bitfns, bound | {var})
        return
    if op in ("forall", "exists") and len(t) == 3:
        _collect(t[2], scalars, arrs, occs, bitfns, bound | {t[1]})
        return
    if op in BIT_FNS:
        bitfns.add(op)
    for x in t[1:]:
        _collect(x, scalars, arrs, occs, bitfns, bound)


def collect_all(terms):
    scalars, arrs, occs, bitfns = set(), set(), set(), set()
    for t in terms:
        _collect(t, scalars, arrs, occs, bitfns)
    return scalars, arrs, occs, bitfns


# ---------------------------------------------------------------------------
# Tradução de termos para Lean
# ---------------------------------------------------------------------------

def _occ_fn_term(arr, occ_fns):
    """Expressão Lean (função Int -> Int) da contagem de ocorrências de um array."""
    if isinstance(arr, str):
        return occ_fns[arr]
    # ("store_arr"/"store", base, p, val)
    _, base, p, val = arr
    inner = _occ_fn_term(base, occ_fns)
    inner_t = inner if isinstance(base, str) else _par(inner)
    base_t = sanitize(base) if isinstance(base, str) else _par(_term(base, occ_fns))
    p_t = _par(_term(p, occ_fns)) if _is_compound(p) else _term(p, occ_fns)
    val_t = _par(_term(val, occ_fns)) if _is_compound(val) else _term(val, occ_fns)
    return f"Prova.occStore {inner_t} {base_t} {p_t} {val_t}"


def _term(t, occ_fns):
    if isinstance(t, int):
        return str(t) if t >= 0 else f"(- {-t})"
    if isinstance(t, str):
        return sanitize(t)
    op = t[0]
    if op == "select":
        arr = t[1]
        a = sanitize(arr) if isinstance(arr, str) else _par(_term(arr, occ_fns))
        return f"Prova.select {a} {_par(_term(t[2], occ_fns)) if _is_compound(t[2]) else _term(t[2], occ_fns)}"
    if op in ("store", "store_arr"):
        arr = t[1]
        a = sanitize(arr) if isinstance(arr, str) else _par(_term(arr, occ_fns))
        return (f"Prova.store {a} {_par(_term(t[2], occ_fns)) if _is_compound(t[2]) else _term(t[2], occ_fns)} "
                f"{_par(_term(t[3], occ_fns)) if _is_compound(t[3]) else _term(t[3], occ_fns)}")
    if op in ("occ", "occ_base"):
        arr, v = t[1], t[2]
        fn = _occ_fn_term(arr, occ_fns)
        fn = _par(fn) if _is_compound(arr) else fn
        return f"{fn} {_par(_term(v, occ_fns)) if _is_compound(v) else _term(v, occ_fns)}"
    if op == "forall" and len(t) == 5:
        _, var, lo, hi, body = t
        return (f"(∀ {sanitize(var)}, {_term(lo, occ_fns)} ≤ {sanitize(var)} → "
                f"{sanitize(var)} < {_term(hi, occ_fns)} → {_term(body, occ_fns)})")
    if op == "forall" and len(t) == 3:
        return f"(∀ {sanitize(t[1])}, {_term(t[2], occ_fns)})"
    if op == "exists" and len(t) == 3:
        return f"(∃ {sanitize(t[1])}, {_term(t[2], occ_fns)})"
    if op == "ite":
        return (f"(if {_term(t[1], occ_fns)} then {_term(t[2], occ_fns)} "
                f"else {_term(t[3], occ_fns)})")
    if op == "add_wrap":
        return f"(({_term(t[1], occ_fns)} + {_term(t[2], occ_fns)}) % {MOD64})"
    if op == "sub_wrap":
        return f"(({_term(t[1], occ_fns)} - {_term(t[2], occ_fns)}) % {MOD64})"
    if op in BIT_FNS:
        fn = BIT_FNS[op]
        return (f"{fn} {_par(_term(t[1], occ_fns)) if _is_compound(t[1]) else _term(t[1], occ_fns)} "
                f"{_par(_term(t[2], occ_fns)) if _is_compound(t[2]) else _term(t[2], occ_fns)}")
    if op in ("+", "-", "*"):
        return (f"({_term(t[1], occ_fns)} {op} {_term(t[2], occ_fns)})")
    if op in ("<", "<=", ">", ">=", "=", "!="):
        sym = {"<": "<", "<=": "≤", ">": ">", ">=": "≥", "=": "=", "!=": "≠"}[op]
        return (f"({_term(t[1], occ_fns)} {sym} {_term(t[2], occ_fns)})")
    if op == "and":
        return "(" + " ∧ ".join(_term(x, occ_fns) for x in t[1:]) + ")"
    if op == "or":
        return "(" + " ∨ ".join(_term(x, occ_fns) for x in t[1:]) + ")"
    if op == "not":
        return f"(¬ {_term(t[1], occ_fns)})"
    raise Unsupported(f"operador não traduzível: {op}")


def _flatten_and(t):
    if isinstance(t, tuple) and t[0] == "and":
        out = []
        for x in t[1:]:
            out += _flatten_and(x)
        return out
    return [t]


def _forall_chain(t):
    """[(var, lo, hi)] dos ∀ aninhados no início de t, mais o corpo final."""
    parts = []
    while isinstance(t, tuple) and t[0] == "forall" and len(t) == 5:
        _, var, lo, hi, body = t
        parts.append((var, lo, hi))
        t = body
    return parts, t


def _subterms(t, op_want, out):
    if isinstance(t, tuple):
        if t[0] == op_want:
            out.append(t)
        for x in t[1:]:
            _subterms(x, op_want, out)


def _select_store_subterms(terms):
    """Subtermos (select (store ...) j) distintos, em ordem de aparição.

    Recursivo: ao encontrar (select (store A' i v) j), também procura o
    (select A' j) correspondente — o fato de McCarthy do nível interno, que o
    omega precisa para fechar a cadeia depois de dividir o nível externo.
    """
    found, seen = [], set()

    def visit(t):
        if isinstance(t, tuple):
            if t[0] == "select" and isinstance(t[1], tuple) \
                    and t[1][0] in ("store", "store_arr"):
                if repr(t) not in seen:
                    seen.add(repr(t))
                    found.append(t)
                visit(("select", t[1][1], t[2]))
            for x in t[1:]:
                visit(x)

    for t in terms:
        visit(t)
    return found


# ---------------------------------------------------------------------------
# Nível LIA (redução via linarith._reduce_ext)
# ---------------------------------------------------------------------------

def reduce_obligation(ob):
    """(hyps_reduzidas, goal_reduzido) em LIA pura, ou None se a redução desistir."""
    try:
        return linarith._reduce_ext(linarith.cone(list(ob["hyps"]), ob["goal"]), ob["goal"])
    except linarith.Giveup:
        return None


def _binders_and_hyps(terms):
    """Binders Lean (só variáveis que realmente ocorrem) + mapa occ."""
    scalars, arrs, occs, bitfns = collect_all(terms)
    occ_fns = {a: f"occ_{sanitize(a)}" for a in sorted(occs)}
    binders = []
    for v in sorted(scalars - arrs):
        binders.append(f"({sanitize(v)} : Int)")
    for a in sorted(arrs):
        binders.append(f"({sanitize(a)} : Prova.Arr)")
    for a in sorted(occs):
        binders.append(f"({occ_fns[a]} : Int → Int)")
    for op in sorted(bitfns):
        binders.append(f"({BIT_FNS[op]} : Int → Int → Int)")
    return binders, occ_fns


def _theorem(name, binders, hyps, goal, proof_lines, comment):
    lines = [f"-- {comment}", f"theorem {name}"]
    for b in binders:
        lines.append(f"    {b}")
    for i, h in enumerate(hyps):
        lines.append(f"    (_h{i} : {h})")
    lines.append(f"    : {goal} := by")
    lines += [f"  {ln}" for ln in proof_lines]
    return "\n".join(lines)


def _nonlinear_monomials(terms):
    """Subtermos (* a b) com a e b não constantes (monômios não-lineares)."""
    out, seen = [], set()
    for t in terms:
        subs = []
        _subterms(t, "*", subs)
        for s in subs:
            if not isinstance(s[1], int) and not isinstance(s[2], int):
                if repr(s) not in seen:
                    seen.add(repr(s))
                    out.append(s)
    return out


def _shape_diff(t1, t2):
    """(x, y) se t1 e t2 diferem só pela troca da variável x por y; None se não.

    "same" significa estruturalmente iguais.
    """
    if t1 == t2:
        return "same"
    if isinstance(t1, str) and isinstance(t2, str):
        return (t1, t2)
    if isinstance(t1, tuple) and isinstance(t2, tuple) and len(t1) == len(t2) \
            and t1[0] == t2[0]:
        diff = "same"
        for a, b in zip(t1[1:], t2[1:]):
            d = _shape_diff(a, b)
            if d is None:
                return None
            if d != "same":
                if diff == "same":
                    diff = d
                elif diff != d:
                    return None
        return diff
    return None


def _congruence_pair(hyps, goal):
    """(x, y): monômio nas hipóteses com x, mesmo monômio no objetivo com y."""
    for m_h in _nonlinear_monomials(hyps):
        for m_g in _nonlinear_monomials([goal]):
            d = _shape_diff(m_h, m_g)
            if d is not None and d != "same":
                return d
    return None


def _bound_candidates(hyps_terms, goal, occ_fns):
    """Limites (have _hbN : a * b ≤ Ua * Ub) para cada monômio não-linear.

    Ua/Ub são literais tais que a ≤ Ua, b ≤ Ub, 0 ≤ b e 0 ≤ Ua são prováveis
    pelo linarith Python (o Lean re-prova cada lado com omega).
    Retorna a lista de linhas de prova, ou None se algum monômio não tem limite.
    """
    mons = _nonlinear_monomials(hyps_terms + [goal])
    if not mons:
        return None
    lits = set()
    for t in hyps_terms + [goal]:
        _collect_ints(t, lits)
    cands = set(lits)
    for L in list(lits):
        cands |= {L + 1, L - 1}
    cands |= {0, 1, 2}
    lines = []
    for k, (_, a, b) in enumerate(mons):
        found = None
        for ua in sorted(cands):
            if ua < 0:
                continue
            if linarith.prove(hyps_terms, ("<=", a, ua)) is not True:
                continue
            for ub in sorted(cands):
                if ub < 0:
                    continue
                if linarith.prove(hyps_terms, ("<=", b, ub)) is not True:
                    continue
                if linarith.prove(hyps_terms, ("<=", 0, b)) is not True:
                    continue
                if linarith.prove(hyps_terms, ("<=", 0, ua)) is not True:
                    continue
                found = (ua, ub)
                break
            if found:
                break
        if found is None:
            return None
        ua, ub = found
        lines.append(f"have _hb{k} : {_term(a, occ_fns)} * {_term(b, occ_fns)} ≤ {ua} * {ub} :="
                     f" Int.mul_le_mul (by omega) (by omega) (by omega) (by omega)")
    lines.append("omega")
    return lines


def _collect_ints(t, out):
    if isinstance(t, int):
        out.add(t)
    elif isinstance(t, tuple):
        for x in t[1:]:
            _collect_ints(x, out)


def tier_a_candidates(name, ob):
    """Lista de (nível, linhas de prova) para a forma reduzida, em ordem de tentativa.

    None se a redução desistir. O nível LIA é a implicação reduzida checada por
    omega; os demais níveis acrescentam um passo não-linear explícito (anel,
    congruência, limite de McCormick via Int.mul_le_mul, grind).
    """
    red = reduce_obligation(ob)
    if red is None:
        return None
    r_hyps, r_goal = red
    flat = []
    for h in r_hyps:
        flat += _flatten_and(h)
    binders, occ_fns = _binders_and_hyps(flat + [r_goal])
    hyps = [_term(h, occ_fns) for h in flat]
    goal = _term(r_goal, occ_fns)
    comment = (f"VC {ob['label']} — nível LIA: redução array/occ/forall -> LIA por "
               f"linarith._reduce_ext (mesmo código que prova a VC em Python); "
               f"o kernel checa a implicação LIA resultante.")
    cands = [("LIA", ["omega"], comment)]
    if _nonlinear_monomials(flat + [r_goal]):
        cands.append(("LIA+anel",
                      ["simp only [Int.add_mul, Int.mul_add, Int.mul_one, Int.one_mul] at *",
                       "omega"],
                      comment + " Passo não-linear: normalização de anel (Int.add_mul/mul_add)."))
        pair = _congruence_pair(flat, r_goal)
        if pair:
            x, y = pair
            cands.append(("LIA+cong",
                          [f"have _eq : {sanitize(x)} = {sanitize(y)} := by omega",
                           "subst _eq",
                           "omega"],
                          comment + " Passo não-linear: congruência (subst) entre monômios."))
        bound = _bound_candidates(flat, r_goal, occ_fns)
        if bound:
            cands.append(("LIA+limite", bound,
                          comment + " Passo não-linear: limite do monômio via Int.mul_le_mul."))
        cands.append(("LIA+grind", ["grind"],
                      comment + " Passo não-linear: grind (último recurso)."))
    return [(lv, _theorem(name, binders, hyps, goal, proof, cmt))
            for lv, proof, cmt in cands]


# ---------------------------------------------------------------------------
# Nível total (tradução direta + lemas de SortPerm.lean)
# ---------------------------------------------------------------------------

def _mccarthy_have(idx, sel):
    """Have com a instância de McCarthy para (select (store A i v) j)."""
    _, store, j = sel
    _, arr, i, v = store
    occ_fns = {}
    a = sanitize(arr) if isinstance(arr, str) else _par(_term(arr, occ_fns))
    ii = _term(i, occ_fns)
    jj = _term(j, occ_fns)
    vv = _term(v, occ_fns)
    sel_txt = f"Prova.select (Prova.store {a} {ii} {vv}) {jj}"
    stmt = (f"({jj} = {ii} ∧ {sel_txt} = {vv}) ∨ "
            f"({jj} ≠ {ii} ∧ {sel_txt} = Prova.select {a} {jj})")
    proof = [
        f"by_cases _h : {jj} = {ii}",
        f"· rw [_h]",
        f"  exact Or.inl ⟨rfl, Prova.select_store_eq _ _ _⟩",
        f"· exact Or.inr ⟨_h, Prova.select_store_ne _ _ _ _ _h⟩",
    ]
    return stmt, proof


def _swap_alternatives(goal_parts, goal_body, flat, occ_fns):
    """Alternativas de troca para objetivos occ sobre store duplo.

    Direta: occ(store(store(A,p,y),q,x), v) = occ(A, v) via occ_swap_preserved.
    Transitiva: occ(store(store(A,p,y),q,x), v) = occ(Outro, v) via troca + o
    invariante (occ(A,w) = occ(Outro,w)) presente nas hipóteses.
    """
    alts = []
    if len(goal_parts) != 1:
        return alts
    gvar = goal_parts[0][0]
    if not (isinstance(goal_body, tuple) and goal_body[0] == "="):
        return alts
    lhs, rhs = goal_body[1], goal_body[2]
    if not (isinstance(lhs, tuple) and lhs[0] == "occ"):
        return alts
    chain, x = lhs[1], lhs[2]
    if not (isinstance(chain, tuple) and chain[0] in ("store", "store_arr")):
        return alts
    _, inner, i2, u2 = chain
    if not (isinstance(inner, tuple) and inner[0] in ("store", "store_arr")):
        return alts
    _, base, i1, u1 = inner
    if not isinstance(base, str):
        return alts
    if not (isinstance(rhs, tuple) and rhs[0] == "occ" and isinstance(rhs[1], str)
            and rhs[2] == x):
        return alts
    other = rhs[1]
    # ld-var -> índice do select que ela carrega
    ld = {}
    for h in flat:
        if isinstance(h, tuple) and h[0] == "=" and isinstance(h[1], str) \
                and isinstance(h[2], tuple) and h[2][0] == "select" and h[2][1] == base:
            ld[h[1]] = h[2][2]

    def as_select(u):
        if isinstance(u, str) and u in ld:
            return ld[u]
        if isinstance(u, tuple) and u[0] == "select" and u[1] == base:
            return u[2]
        return None

    s1, s2 = as_select(u1), as_select(u2)
    if s1 is None or s2 is None:
        return alts
    if repr(s1) != repr(i2) or repr(s2) != repr(i1):
        return alts
    rw_vars = [u for u in (u1, u2) if isinstance(u, str) and u in ld]
    rw_idx = [i for i, h in enumerate(flat)
              if isinstance(h, tuple) and h[0] == "=" and isinstance(h[1], str)
              and h[1] in rw_vars]
    rw_txt = ("rw [" + ", ".join(f"_h{i}" for i in rw_idx) + "]; " if rw_idx else "")
    occ_fn = f"occ_{sanitize(base)}"
    gvar_t = sanitize(gvar) if isinstance(gvar, str) else "v"
    swap_call = (f"Prova.occ_swap_preserved {occ_fn} {sanitize(base)} "
                 f"{_term(i1, occ_fns)} {_term(i2, occ_fns)} {gvar_t} (by omega)")
    if other == base:
        alts.append(f"({rw_txt}exact {swap_call})")
    else:
        for k, h in enumerate(flat):
            parts, body = _forall_chain(h)
            if len(parts) == 1 and isinstance(body, tuple) and body[0] == "=" \
                    and isinstance(body[1], tuple) and body[1][0] == "occ" \
                    and body[1][1] == base \
                    and isinstance(body[2], tuple) and body[2][0] == "occ" \
                    and body[2][1] == other:
                alts.append(f"({rw_txt}exact ({swap_call}).trans "
                            f"(_h{k} {gvar_t} (by omega) (by omega)))")
                break
    return alts


def _select_le_shape(body):
    """body = (<= (select A x) (select A y)) -> (A, x, y) ou None.

    A é o termo do array (string ou cadeia de store); a base interna é
    _innermost_base(A). Para os lemas bubble o array deve ser simples;
    para aplicação de invariantes / max-exit vale a base interna.
    """
    if not (isinstance(body, tuple) and body[0] == "<="):
        return None
    l, r = body[1], body[2]
    if not (isinstance(l, tuple) and l[0] == "select"
            and isinstance(r, tuple) and r[0] == "select"
            and repr(l[1]) == repr(r[1])):
        return None
    return (l[1], l[2], r[2])


def _bubble_alternatives(goal_parts, goal_body, flat, occ_fns):
    """Alternativas via bubble_suffix_step / bubble_partition_step (SortPerm.lean)."""
    alts = []
    if len(goal_parts) != 2:
        return alts
    sel = _select_le_shape(goal_body)
    if sel is None:
        return alts
    arr, gx, gy = sel
    if not isinstance(arr, str):
        return alts
    if gx != goal_parts[0][0] or gy != goal_parts[1][0]:
        return alts
    a_t, b_t = sanitize(gx), sanitize(gy)
    arr_t = sanitize(arr)
    h_suf = h_part = h_max = None
    for k, h in enumerate(flat):
        parts, body = _forall_chain(h)
        s2 = _select_le_shape(body)
        if s2 is None or repr(s2[0]) != repr(arr):
            continue
        if len(parts) == 2 and s2[1] == parts[0][0] and s2[2] == parts[1][0]:
            (x, lo1, hi1), (y, lo2, hi2) = parts
            if repr(lo1) != "0" and repr(hi1) == repr(hi2) \
                    and repr(lo2) == repr(("+", x, 1)):
                h_suf = (k, lo1, hi1)
            elif repr(lo1) == "0" and repr(hi1) == repr(lo2):
                h_part = (k, hi1, hi2)
        elif len(parts) == 1 and s2[1] == parts[0][0]:
            (x, lo1, hi1) = parts[0]
            if repr(lo1) == "0":
                h_max = (k, hi1)
    if h_suf is not None and h_part is not None:
        ks, m_t, n_t = h_suf
        kp = h_part[0]
        m_s, n_s = _term(m_t, occ_fns), _term(n_t, occ_fns)
        suf = (f"(fun x y hx hxy hy => _h{ks} x hx (by omega) y (by omega) hy)")
        part = (f"(fun x y hx0 hxm hmy hyn => _h{kp} x hx0 hxm y hmy hyn)")
        alts.append(f"(exact Prova.bubble_suffix_step "
                    f"{arr_t} {m_s} {n_s} {a_t} {b_t} {suf} {part} "
                    f"(by omega) (by omega) (by omega) (by omega))")
    return alts


def _bubble_partition_lines(goal_parts, goal_body, flat, occ_fns):
    """Prova completa (fora do first) via bubble_partition_step.

    Separada porque usa `have` + `rw` antes do `exact` — numa só linha dentro
    do `first`, o `;` depois do bloco `by` seria lido como parte dele.
    """
    if len(goal_parts) != 2:
        return None
    sel = _select_le_shape(goal_body)
    if sel is None:
        return None
    arr, gx, gy = sel
    if not isinstance(arr, str):
        return None
    if gx != goal_parts[0][0] or gy != goal_parts[1][0]:
        return None
    h_part = h_max = None
    for k, h in enumerate(flat):
        parts, body = _forall_chain(h)
        s2 = _select_le_shape(body)
        if s2 is None or repr(s2[0]) != repr(arr):
            continue
        if len(parts) == 2 and s2[1] == parts[0][0] and s2[2] == parts[1][0]:
            (x, lo1, hi1), (y, lo2, hi2) = parts
            if repr(lo1) == "0" and repr(hi1) == repr(lo2):
                h_part = (k, hi1, hi2)
        elif len(parts) == 1 and s2[1] == parts[0][0]:
            (x, lo1, hi1) = parts[0]
            if repr(lo1) == "0":
                h_max = (k, hi1)
    if h_part is None or h_max is None:
        return None
    kp, m_t, n_t = h_part
    km, j_t = h_max
    a_t, b_t = sanitize(gx), sanitize(gy)
    arr_t = sanitize(arr)
    m_s, n_s = _term(m_t, occ_fns), _term(n_t, occ_fns)
    j_s = _term(j_t, occ_fns)
    part = f"(fun x y hx0 hxm hmy hyn => _h{kp} x hx0 hxm y hmy hyn)"
    max_ad = f"(fun x hx0 hxm => _h{km} x hx0 (by omega))"
    lines = []
    if repr(j_t) != repr(("-", m_t, 1)):
        lines.append(f"have _hj : {j_s} = {m_s} - 1 := by omega")
        lines.append(f"rw [_hj] at _h{km}")
    lines.append(f"exact Prova.bubble_partition_step {arr_t} {m_s} {n_s} {a_t} {b_t} "
                 f"{part} {max_ad} (by omega) (by omega) (by omega) (by omega)")
    return lines


def _scalar_hyps(terms):
    """Hipóteses sem forall/select/occ/store (LIA pura), para checar limites."""
    out = []
    for t in terms:
        if isinstance(t, tuple) and t[0] in ("forall", "select", "store", "store_arr",
                                             "occ", "occ_base"):
            continue
        if isinstance(t, tuple) and any(
                isinstance(x, tuple) and x[0] in ("forall", "select", "store",
                                                  "store_arr", "occ", "occ_base")
                for x in t[1:]):
            continue
        out.append(t)
    return out


def _subst(t, var, repl):
    if t == var:
        return repl
    if isinstance(t, tuple):
        if t[0] == "forall":
            return t
        return (t[0],) + tuple(_subst(x, var, repl) for x in t[1:])
    return t


def _apply_invariants_alternative(goal_parts, goal_body, flat, occ_fns):
    """Aplica invariantes ∀ (select A x ≤ select A y) em pares de índices
    candidatos e fecha com omega (que divide os casos das disjunções de McCarthy)."""
    if len(goal_parts) != 2:
        return []
    sel = _select_le_shape(goal_body)
    if sel is None:
        return []
    arr, gx, gy = sel
    if gx != goal_parts[0][0] or gy != goal_parts[1][0]:
        return []
    arr_base = _innermost_base(arr)
    cands = {gx, gy}
    for t in flat + [goal_body]:
        subs = []
        _subterms(t, "select", subs)
        for s in subs:
            if isinstance(s[2], str):
                cands.add(s[2])
        parts, _ = _forall_chain(t)
        for (_, lo, hi) in parts:
            for e in (lo, hi):
                if isinstance(e, str):
                    cands.add(e)
    scalar = _scalar_hyps(flat)
    # contexto para checar limites: hipóteses LIA + limites do próprio objetivo
    (ga, glo_a, ghi_a), (gb, glo_b, ghi_b) = goal_parts
    ctx = scalar + [("<=", glo_a, ga), ("<", ga, ghi_a),
                    ("<=", glo_b, gb), ("<", gb, ghi_b)]
    haves = []
    for k, h in enumerate(flat):
        parts, body = _forall_chain(h)
        if len(parts) != 2:
            continue
        s2 = _select_le_shape(body)
        if s2 is None or repr(_innermost_base(s2[0])) != repr(arr_base):
            continue
        a2, (x, lo1, hi1), (y, lo2, hi2) = s2[0], parts[0], parts[1]
        if s2[1] != x or s2[2] != y:
            continue
        found = []
        for u in sorted(cands):
            for v in sorted(cands):
                checks = [("<=", _subst(lo1, x, u), u), ("<", u, _subst(hi1, x, u)),
                          ("<=", _subst(_subst(lo2, x, u), y, v), v),
                          ("<", v, _subst(_subst(hi2, x, u), y, v))]
                if all(linarith.prove(ctx, (op, l, r)) is True for op, l, r in checks):
                    found.append((u, v))
        for (u, v) in found:
            haves.append(
                f"have _hApp{len(haves)} : {_term(('<=', ('select', a2, u), ('select', a2, v)), occ_fns)} := "
                f"_h{k} {_term(u, occ_fns)} (by omega) (by omega) "
                f"{_term(v, occ_fns)} (by omega) (by omega)")
    if not haves:
        return []
    a_t, b_t = sanitize(gx), sanitize(gy)
    return ["(" + "; ".join(haves) + "; omega)"]


def _max_exit_candidate(goal_parts, goal_body, flat, occ_fns):
    """Prova completa (fora do first) para o invariante de máximo no fim do laço:
    ∀ a ∈ [lo,hi): A[a] ≤ A[e], via o invariante A[a] ≤ A[e'] + análise de casos a = e'."""
    if len(goal_parts) != 1:
        return None
    sel = _select_le_shape(goal_body)
    if sel is None:
        return None
    arr, gx, e = sel
    if gx != goal_parts[0][0]:
        return None
    arr_base = _innermost_base(arr)
    for k, h in enumerate(flat):
        parts, body = _forall_chain(h)
        if len(parts) != 1:
            continue
        s2 = _select_le_shape(body)
        if s2 is None or repr(_innermost_base(s2[0])) != repr(arr_base) \
                or s2[1] != parts[0][0]:
            continue
        e2 = s2[2]
        if repr(e2) == repr(e):
            continue
        a_t = sanitize(gx)
        arr_t, e2_t = sanitize(s2[0]), _term(e2, occ_fns)
        lines = [
            f"by_cases _ha : {a_t} = {e2_t}",
            "· subst _ha",
            "  omega",
            f"· have _h1 : {_term(('<=', ('select', s2[0], gx), ('select', s2[0], e2)), occ_fns)} := "
            f"_h{k} {a_t} (by omega) (by omega)",
            "  omega",
        ]
        return lines
    return None


def _forall_apply_alternatives(goal_parts, hyps):
    """Alternativas (exact hF ...) para cada hipótese ∀ compatível.

    Sem `intro`: o objetivo já foi introduzido pelo `intro` compartilhado.
    """
    alts = []
    gvars = [v for (v, _, _) in goal_parts]
    if not gvars:
        return alts
    for i, h in enumerate(hyps):
        parts, _ = _forall_chain(h)
        if len(parts) != len(goal_parts):
            continue
        args = []
        for (gv, _, _), (_, lo, hi) in zip(goal_parts, parts):
            args.append(sanitize(gv))
            args.append("(by omega)")
            args.append("(by omega)")
        alts.append(f"(exact _h{i} {' '.join(args)})")
    return alts


def tier_b_theorem(name, ob):
    """Teorema total a partir da obrigação original; None se não traduzível.

    Retorna a lista de candidatos (nível, texto) em ordem de tentativa: a
    bateria `first` (McCarthy, omega, troca, bubble, invariantes, forall-apply)
    e, quando aplicável, o candidato de máximo-no-fim-do-laço (prova com
    análise de casos, fora do `first`).
    """
    hyps0 = linarith.cone(list(ob["hyps"]), ob["goal"])
    flat = []
    for h in hyps0:
        flat += _flatten_and(h)
    try:
        binders, occ_fns = _binders_and_hyps(flat + [ob["goal"]])
        hyps = [_term(h, occ_fns) for h in flat]
        goal = _term(ob["goal"], occ_fns)
    except Unsupported:
        return None
    # Haves de McCarthy para cada select-sobre-store presente
    have_lines = []
    for k, sel in enumerate(_select_store_subterms(flat + [ob["goal"]])):
        stmt, proof = _mccarthy_have(k, sel)
        have_lines.append(f"have _mc_{k} : {stmt} := by")
        have_lines += [f"  {ln}" for ln in proof]
    goal_parts, goal_body = _forall_chain(ob["goal"])
    # Intro compartilhado: as vars do ∀ entram em escopo ANTES dos haves de
    # McCarthy, que as mencionam nos índices dos selects. Sem ele, os haves
    # seriam "unknown identifier" (verificado em vc_sort_perm_29/30/31).
    proof_head = []
    if goal_parts:
        proof_head.append("intro " + " ".join(
            f"{sanitize(v)} _ _" for (v, _, _) in goal_parts))
    proof_head += have_lines
    alts = ["assumption", "omega"]
    # Nota: NÃO incluir aqui a alternativa
    #   (simp only [Prova.occStore, Prova.iteEq]; repeat split; all_goals omega)
    # Ela deixa objetivos sem resolver sem lançar erro, e o `first` não
    # retrocede para as alternativas seguintes (verificado em vc_sort_perm_32).
    alts += _swap_alternatives(goal_parts, goal_body, flat, occ_fns)
    alts += _bubble_alternatives(goal_parts, goal_body, flat, occ_fns)
    alts += _apply_invariants_alternative(goal_parts, goal_body, flat, occ_fns)
    alts += _forall_apply_alternatives(goal_parts, flat)
    if len(alts) == 1:
        proof0 = proof_head + alts
    else:
        proof0 = proof_head + ["first"] + [f"  | {a}" for a in alts]
    comment = (f"VC {ob['label']} — nível total: obrigação original traduzida termo a "
               f"termo; lemas de SortPerm.lean + omega.")
    cands = [("total", _theorem(name, binders, hyps, goal, proof0, comment))]
    mx = _max_exit_candidate(goal_parts, goal_body, flat, occ_fns)
    if mx is not None:
        cands.append(("total+max",
                      _theorem(name, binders, hyps, goal, proof_head + mx,
                               comment + " Passo: máximo no fim do laço (análise de casos).")))
    bp = _bubble_partition_lines(goal_parts, goal_body, flat, occ_fns)
    if bp is not None:
        cands.append(("total+bubble",
                      _theorem(name, binders, hyps, goal, proof_head + bp,
                               comment + " Passo: bubble_partition_step (SortPerm.lean).")))
    return cands


# ---------------------------------------------------------------------------
# Geração e verificação
# ---------------------------------------------------------------------------

def _prelude():
    """Conteúdo de lean/Prova/SortPerm.lean (definições e lemas reutilizados)."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", "lean", "Prova", "SortPerm.lean")
    with open(path, encoding="utf-8") as f:
        return f.read().rstrip() + "\n"


def _stack_theorem(name, label):
    """Teorema trivial para obrigação de pilha ("N <= M" com números)."""
    m = re.fullmatch(r"\s*(\d+)\s*<=\s*(\d+)\s*", label)
    if not m:
        return None
    a, b = m.groups()
    return _theorem(name, [], [], f"{a} ≤ {b}", ["omega"],
                    f"VC pilha: {a} ≤ {b} (números concretos).")


def _render_file(header, prelude, cands, idx, active):
    """Monta o texto do arquivo e o mapa teorema -> (linha inicial, linha final)."""
    lines = list(header) + [""] + prelude.split("\n") + [""]
    spans = {}
    for name in cands:
        if name not in active:
            continue
        start = len(lines) + 1
        text = cands[name][idx[name]][1]
        lines += text.split("\n")
        spans[name] = (start, len(lines))
        lines.append("")
    return "\n".join(lines), spans


def _failing_theorems(output, spans):
    """Nomes dos teoremas que contêm um erro do Lean (por número de linha)."""
    bad = set()
    for m in re.finditer(r":(\d+):\d+: error", output):
        bad.add(int(m.group(1)))
    return [name for name, (s, e) in spans.items()
            if any(s <= ln <= e for ln in bad)]


def _compile_with_fallbacks(path, header, prelude, cands, lean_bin):
    """Escreve o arquivo tentando os candidatos em ordem até compilar.

    Retorna (níveis escolhidos por teorema, teoremas descartados, avisos).
    Um teorema sem candidato que compile é descartado (vira lacuna registrada).
    """
    idx = {name: 0 for name in cands}
    active = set(cands)
    warnings = ""
    while True:
        text, spans = _render_file(header, prelude, cands, idx, active)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        ok, out, err = verify_file(path, lean_bin)
        if ok:
            break
        output = out + "\n" + err
        failing = _failing_theorems(output, spans)
        if not failing:
            if re.search(r": error[: ]", output):
                raise RuntimeError(f"falha de verificação fora dos teoremas em {path}:\n{output}")
            warnings = output  # só avisos: o arquivo compila
            break
        bumped = False
        for name in failing:
            if name in active and idx[name] + 1 < len(cands[name]):
                idx[name] += 1
                bumped = True
        if not bumped:
            dropped = [n for n in failing if n in active]
            if not dropped:
                raise RuntimeError(f"falha de verificação sem teorema associado em {path}:\n{output}")
            active -= set(dropped)
            if not active:
                break
    levels = {name: cands[name][idx[name]][0] for name in active}
    gaps = sorted(set(cands) - active)
    return levels, gaps, warnings


def generate_certs(P, out_dir, lean_bin=None):
    """Gera um .lean por função em out_dir. Retorna (relatório, arquivos).

    P é um Program de provac.program.build. Só obrigações com status "proved"
    recebem certificado; as demais são contadas como sem certificado. Cada
    teorema é verificado com o Lean; candidatos alternativos são tentados em
    ordem e o teorema sem candidato que compile é descartado (lacuna).
    """
    os.makedirs(out_dir, exist_ok=True)
    status = {}
    for r in P.results:
        for i, o in enumerate(r["obligations"]):
            status[(r["fn"], i)] = o.get("status")
    # obrigações de pilha: estão no fim dos resultados, sem contraparte em cx.obs
    stack_obs = {}
    for r in P.results:
        for o in r["obligations"]:
            if o["label"].startswith("pilha:"):
                stack_obs[r["fn"]] = o
    report, files = {}, {}
    prelude = _prelude()
    header = [
        "/- Certificados Lean 4 gerados por `prova.py cert` (Fase 9).",
        "   Cada teorema corresponde a uma obrigação provada pelo verificador.",
        "   Nível LIA: implicação LIA reduzida por linarith._reduce_ext, checada por omega.",
        "   Nível total: obrigação original traduzida termo a termo; lemas de SortPerm.lean.",
        "   Níveis LIA+anel/cong/limite/grind: LIA + um passo não-linear explícito.",
        "   Nenhum certificado contém sorry ou axiom. -/",
    ]
    for fn_obj, cx in P.compiled:
        fn = fn_obj.name
        cands = {}
        total = proved = 0
        for i, ob in enumerate(cx.obs):
            total += 1
            st = status.get((fn, i))
            if st != "proved":
                continue
            proved += 1
            name = f"vc_{sanitize(fn)}_{i}"
            lst = tier_a_candidates(name, ob)
            if lst is None:
                lst = tier_b_theorem(name, ob)
            if lst:
                cands[name] = lst
        if fn in stack_obs:
            o = stack_obs[fn]
            total += 1
            if o.get("status") == "proved":
                proved += 1
                th = _stack_theorem(f"vc_{sanitize(fn)}_pilha", o["goal"])
                if th is not None:
                    cands[f"vc_{sanitize(fn)}_pilha"] = [("LIA", th)]
        if not cands:
            continue
        path = os.path.join(out_dir, f"{sanitize(fn)}.lean")
        levels, gaps, warnings = _compile_with_fallbacks(path, header, prelude, cands, lean_bin)
        files[fn] = path
        report[fn] = {"total": total, "proved": proved, "certified": len(levels),
                      "levels": levels, "gaps": gaps, "warnings": warnings}
    return report, files


def find_lean():
    """Localiza o binário lean (PATH ou ~/.elan/bin/lean), ou None."""
    lean = shutil.which("lean")
    if lean:
        return lean
    for cand in (os.path.expanduser("~/.elan/bin/lean"),
                 os.path.expanduser("~/.elan/bin/lean.exe")):
        if os.path.exists(cand):
            return cand
    return None


def verify_file(path, lean_bin=None, timeout=180):
    """Roda lean num arquivo; retorna (ok, stdout, stderr)."""
    lean_bin = lean_bin or find_lean()
    if lean_bin is None:
        return None, "", "lean não encontrado"
    p = subprocess.run([lean_bin, path], capture_output=True, text=True,
                       encoding="utf-8", timeout=timeout)
    ok = p.returncode == 0 and not p.stdout.strip() and not p.stderr.strip()
    return ok, p.stdout, p.stderr


def verify_dir(out_dir, lean_bin=None, timeout=180):
    """Verifica todos os .lean de out_dir; retorna {arquivo: (ok, stdout, stderr)}."""
    out = {}
    for name in sorted(os.listdir(out_dir)):
        if name.endswith(".lean"):
            out[name] = verify_file(os.path.join(out_dir, name), lean_bin, timeout)
    return out


def certify_source(text, out_dir, lean_bin=None):
    """Pipeline completa: verifica, gera e checa certificados. Retorna relatório."""
    from .program import build_safe
    P = build_safe(text)
    report, files = generate_certs(P, out_dir, lean_bin)
    verified = verify_dir(out_dir, lean_bin)
    total = sum(r["total"] for r in report.values())
    proved = sum(r["proved"] for r in report.values())
    certified = sum(r["certified"] for r in report.values())
    gaps = {fn: r["gaps"] for fn, r in report.items() if r["gaps"]}
    warnings = {fn: r["warnings"] for fn, r in report.items() if r["warnings"]}
    failed = [r["fn"] for r in P.results
              if any(o.get("status") == "failed" for o in r["obligations"])]
    pending = [r["fn"] for r in P.results
               if any(o.get("status") in ("tested", "unknown") for o in r["obligations"])]
    return {"report": report, "files": files, "verified": verified,
            "total": total, "proved": proved, "certified": certified,
            "gaps": gaps, "warnings": warnings,
            "failed_fns": failed, "pending_fns": pending}
