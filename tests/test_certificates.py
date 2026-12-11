"""Testes dos certificados Lean (Fase 9, M9.4).

Gera os certificados de cada exemplo do roadmap com `provac.cert` e roda
o `lean` neles. Exige: 0 erros, 0 warnings, 0 `sorry`, 0 `axiom` — verificado
por teste, não só por declaração:
  - `lean` sai com código 0 e saída vazia (sem erros nem warnings);
  - o texto dos certificados (fora de comentários) não contém os tokens
    `sorry`, `axiom` ou `sorryAx`;
  - `#print axioms` de cada teorema depende só dos axiomas padrão do Lean
    (`propext`, `Classical.choice`, `Quot.sound`) — nunca `sorryAx`.
Sem Lean no PATH (nem em ~/.elan/bin): skip (mesmo padrão do boot Linux).
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest

from _util import ROOT, example
from provac.cert import certify_source, find_lean

EXAMPLES = ["sum_to", "copy_bytes", "ring_buffer", "packet_inspector", "sort_perm"]
STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}


def _strip_comments(text):
    # Comentários de bloco /- ... -/ (não aninhados nos arquivos gerados)
    text = re.sub(r"/-.*?-/", " ", text, flags=re.DOTALL)
    # Comentários de linha -- ...
    text = re.sub(r"--[^\n]*", " ", text)
    return text


def _check_file(path):
    """Roda `lean` no arquivo e verifica 0 erros/warnings + axiomas padrão."""
    lean = find_lean()
    text = open(path, encoding="utf-8").read()
    stripped = _strip_comments(text)
    for token in ("sorry", "axiom", "sorryAx"):
        assert not re.search(r"\b" + re.escape(token) + r"\b", stripped), (
            f"{path}: token proibido {token!r} no certificado")
    res = subprocess.run([lean, path], capture_output=True, text=True,
                         timeout=600)
    assert res.returncode == 0, f"{path}: lean falhou\n{res.stdout}{res.stderr}"
    assert res.stdout == "" and res.stderr == "", (
        f"{path}: lean emitiu saída (erros/warnings)\n{res.stdout}{res.stderr}")
    # Verificação de axiomas: anexa #print axioms e confere a dependência.
    names = re.findall(r"^theorem (vc_[A-Za-z0-9_]+)", text, flags=re.MULTILINE)
    assert names, f"{path}: nenhum teorema vc_ encontrado"
    with tempfile.NamedTemporaryFile("w", suffix=".lean", delete=False,
                                     encoding="utf-8") as tmp:
        tmp.write(text)
        for name in names:
            tmp.write(f"\n#print axioms {name}")
        ax_path = tmp.name
    try:
        res = subprocess.run([lean, ax_path], capture_output=True, text=True,
                             timeout=600)
        assert res.returncode == 0, (
            f"{path}: #print axioms falhou\n{res.stdout}{res.stderr}")
        assert "sorryAx" not in res.stdout, (
            f"{path}: sorryAx nas dependências\n{res.stdout}")
        for line in res.stdout.splitlines():
            m = re.search(r"depends on axioms: \[(.*)\]", line)
            if m:
                deps = {a.strip() for a in m.group(1).split(",") if a.strip()}
                assert deps <= STANDARD_AXIOMS, (
                    f"{path}: axiomas não padrão {deps}\n{line}")
    finally:
        os.unlink(ax_path)


def test_certificates_all_examples_compile_and_cover():
    lean = find_lean()
    if lean is None:
        raise unittest.SkipTest("precisa de `lean` no PATH (ou em ~/.elan/bin)")
    for name in EXAMPLES:
        src = example(name)
        with tempfile.TemporaryDirectory(prefix=f"cert-{name}-") as out_dir:
            rep = certify_source(src, out_dir)
            assert rep["total"] > 0, f"{name}: nenhuma obrigação encontrada"
            assert rep["certified"] == rep["proved"] == rep["total"], (
                f"{name}: cobertura parcial — "
                f"{rep['certified']}/{rep['proved']} de {rep['total']} "
                f"(gaps: {[g for r in rep['report'].values() for g in r['gaps']]})")
            for fn, r in rep["report"].items():
                assert not r["warnings"], f"{name}/{fn}: warnings do lean: {r['warnings']}"
            assert rep["verified"], f"{name}: lean não verificou os arquivos"
            for fname in sorted(os.listdir(out_dir)):
                if fname.endswith(".lean"):
                    _check_file(os.path.join(out_dir, fname))


def test_cert_cli_exit_zero():
    """`prova.py cert` no exemplo menor sai com código 0."""
    lean = find_lean()
    if lean is None:
        raise unittest.SkipTest("precisa de `lean` no PATH (ou em ~/.elan/bin)")
    with tempfile.TemporaryDirectory(prefix="cert-cli-") as out_dir:
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "prova.py"), "cert",
             os.path.join(ROOT, "examples", "sum_to.prova"),
             "--out", out_dir],
            capture_output=True, text=True, timeout=600,
            env={**os.environ, "PATH": os.path.dirname(lean) + os.pathsep + os.environ.get("PATH", "")})
        assert res.returncode == 0, (
            f"prova.py cert falhou\n{res.stdout}{res.stderr}")
        assert os.path.exists(os.path.join(out_dir, "sum_to.lean"))
