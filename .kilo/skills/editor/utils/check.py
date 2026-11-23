#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""check.py — оркестратор редакционных проверок скилла editor: один запуск вместо четырёх.

Запуск:
    python .kilo/skills/editor/utils/check.py develop/<slug>/<slug>.md
    python .kilo/skills/editor/utils/check.py <doc> --spell
    python .kilo/skills/editor/utils/check.py <doc> --calcs %TEMP%\\kilo\\<slug>\\calcs.json

Что делает:
  * сам решает, что запускать: lint — всегда; links — только если в тексте есть
    http-адреса; calcs — только если передан журнал или --expr; spell — только по
    явному --spell (сеть, чанки, самый дорогой прогон);
  * гоняет выбранные проверки параллельно; падение одной не роняет остальные и
    не выдаётся за чистоту — фиксится находкой UNVERIFIED;
  * сравнивает находки с прошлым прогоном по отпечатку: впервые — NEW, пережила
    раунд правок — SURVIVED; выжившую не чинят второй раз, её принимают текстом
    документа или снимают категорией;
  * печатает находки группами (check+code) примерами, а не поштучным списком;
  * ведёт счёт раундов во временной директории и выдаёт вердикт CONTINUE / SHIP /
    ESCALATE: бюджет остановки проверяется машиной, а не памятью автора.

Код выхода: 0 — SHIP, 1 — есть MAJOR к разбору, 2 — есть BLOCKER,
3 — бюджет раундов исчерпан или блокер встретился второй раз: нужен человек.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
BLOCKER, MAJOR, MINOR, INFO = "BLOCKER", "MAJOR", "MINOR", "INFO"
_SEV = {BLOCKER: 0, MAJOR: 1, MINOR: 2, INFO: 3}
SCRIPTS = {"lint": "doc_lint.py", "links": "link_check.py",
           "calcs": "calc_verify.py", "spell": "spell_ru.py"}
KIT_ORDER = ("lint", "links", "calcs", "spell")
LINK_RE = re.compile(r"https?://|www\.", re.I)
EXAMPLES_PER_GROUP = 3
KEEP_FPS = 3  # отпечатки, отсутствующие дольше этого числа раундов, забываются


def norm_msg(msg: str) -> str:
    return re.sub(r"\s+", " ", (msg or "").strip().lower())


def fmt_num(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == int(f):
        return f"{int(f):,}".replace(",", " ")
    return f"{f:.6g}"


def fingerprint(check: str, code: str, msg: str) -> str:
    # Номер строки в отпечаток не входит: правки сдвигают строки, а находка та же
    return f"{check}|{code}|{norm_msg(msg)[:60]}"


def run_script(check: str, extra: list[str], timeout: float):
    cmd = [sys.executable, str(HERE / SCRIPTS[check]), *extra, "--json"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"таймаут {timeout:.0f} с"
    except OSError as exc:
        return None, f"скрипт не запущен: {exc}"
    try:
        return json.loads(p.stdout[p.stdout.find("{"):]), None
    except ValueError:
        tail = (p.stderr or p.stdout).strip()[-200:]
        return None, f"нет JSON-вывода (код {p.returncode}): {tail}"


def unify(check: str, data: dict) -> list[dict]:
    out = []
    if check == "calcs":
        for e in data.get("errors", []):
            out.append({"sev": BLOCKER, "code": "EXPR", "line": 0, "msg": e})
        for r in data.get("rows", []):
            if r.get("ok"):
                continue
            sev = BLOCKER if float(r.get("rel") or 0) > 0.01 else MAJOR
            out.append({"sev": sev, "code": "MISMATCH", "line": 0,
                        "msg": f"{r.get('label')}: ожидалось {fmt_num(r.get('expected'))}, "
                               f"получилось {fmt_num(r.get('got'))}"})
        for u in data.get("uncovered", []):
            out.append({"sev": MAJOR, "code": "UNCOVERED", "line": u.get("line", 0),
                        "msg": f"число {u.get('raw')} не верифицировано",
                        "evidence": ""})
        return out
    for f in data.get("findings", []):
        item = {k: f.get(k) for k in ("sev", "code", "line", "msg")}
        if f.get("evidence"):
            item["evidence"] = f["evidence"]
        if f.get("cat"):
            item["msg"] = f"{item['msg']} [{f['cat']}]"
        out.append(item)
    return out


def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(st, dict) and "rounds" in st:
            return st
    except (OSError, ValueError):
        pass
    return {"rounds": 0, "fps": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def classify(findings: list[dict], state: dict, round_no: int):
    """Проставляет статус: NEW — впервые, SURVIVED — пережила раунд правок.

    Отпечаток, отсутствовавший в прошлом прогоне, считается новой находкой (occ=1):
    она была снята и вернулась — это регресс, а не третья попытка правки.
    """
    fps = state["fps"]
    seen = set()
    for f in findings:
        fp = fingerprint(f["check"], f["code"], f["msg"])
        f["fp"] = fp
        prev = fps.get(fp)
        if prev is not None and int(prev.get("round", 0)) == round_no - 1:
            f["status"], f["occ"] = "SURVIVED", int(prev.get("occ", 1)) + 1
        else:
            f["status"], f["occ"] = "NEW", 1
        seen.add(fp)
        fps[fp] = {"occ": f["occ"], "round": round_no, "sev": f["sev"],
                   "check": f["check"], "code": f["code"]}
    for fp in [fp for fp, v in fps.items() if round_no - int(v.get("round", 0)) > KEEP_FPS]:
        del fps[fp]
    gone = [fp for fp, v in fps.items() if fp not in seen and v.get("round") == round_no - 1]
    return gone


def pick_kit(args, text: str) -> tuple[list[str], list[str]]:
    if args.only:
        kit = [c for c in KIT_ORDER if c in args.only]
        skipped = [f"{c} (не в --only)" for c in KIT_ORDER if c not in args.only]
        return [c for c in kit if c not in args.skip], skipped
    kit, skipped = [], []
    if "lint" not in args.skip:
        kit.append("lint")
    if args.no_links or "links" in args.skip or not LINK_RE.search(text):
        why = ("--no-links" if args.no_links
               else "--skip" if "links" in args.skip else "в тексте нет http-адресов")
        skipped.append(f"links ({why})")
    else:
        kit.append("links")
    if args.calcs or args.expr:
        kit.append("calcs")
    else:
        skipped.append("calcs (нет журнала: --calcs или --expr)")
    if args.spell:
        kit.append("spell")
    else:
        skipped.append("spell (не запросил: --spell)")
    return kit, skipped


def build_args(check: str, args, doc: str) -> list[str]:
    if check == "lint":
        out = [doc]
        if args.internal:
            out.append("--internal")
        if args.asof:
            out += ["--asof", args.asof]
        if args.max_sentence_words:
            out += ["--max-sentence-words", str(args.max_sentence_words)]
        if args.acronym_whitelist:
            out += ["--acronym-whitelist", args.acronym_whitelist]
        if args.audience_known:
            out += ["--audience-known", args.audience_known]
        if args.glossary_heading:
            out += ["--glossary-heading", args.glossary_heading]
    elif check == "links":
        out = [doc, "--timeout", str(args.link_timeout)]
        if args.offline:
            out.append("--skip-network")
    elif check == "calcs":
        out = ["--doc", doc]
        if args.calcs:
            out += ["--checks", args.calcs]
        if args.expr:
            out += ["--expr", args.expr, "--expect", args.expect or "",
                    "--label", args.label or "расчёт"]
        if args.asof:
            out += ["--asof", args.asof]
        out = [a for a in out if a != ""]
    elif check == "spell":
        out = [doc]
        out.append("--allow-send" if args.allow_send else "--pii")
        if args.endpoint:
            out += ["--endpoint", args.endpoint]
    return out


def verdict(survived_blockers, open_blockers, open_majors, round_no, max_rounds):
    if survived_blockers:
        return "ESCALATE", 3, "блокер пережил раунд правок: правка не сработала, нужен человек"
    if open_blockers:
        if round_no >= max_rounds:
            return "ESCALATE", 3, f"раундов {round_no}/{max_rounds}, блокеры остались"
        return "CONTINUE", 2, f"чинить BLOCKER ({len(open_blockers)}) за один проход"
    if open_majors:
        if round_no >= max_rounds:
            return "SHIP", 0, f"бюджет исчерпан: MAJOR ({len(open_majors)}) приняты как есть"
        return "CONTINUE", 1, f"разобрать MAJOR ({len(open_majors)}) за один проход"
    return "SHIP", 0, "BLOCKER и MAJOR закрыты"


NEXT_STEP = {
    "CONTINUE": "Дальше: один проход правками по блоку «ЧИНИТЬ», затем повторный запуск.",
    "SHIP": "Дальше: сдавай документ. Правок больше нет.",
    "ESCALATE": "Дальше: остановись и задай пользователю вопрос по существу — "
                "какого факта, доступа или решения не хватает.",
}


def report(doc, round_no, max_rounds, kit, skipped, findings, gone, vd, code, why,
           show_minor, json_out):
    if json_out:
        print(json.dumps({"doc": doc, "round": round_no, "max_rounds": max_rounds,
                          "kit": kit, "skipped": skipped, "verdict": vd, "exit": code,
                          "why": why, "resolved": len(gone), "findings": findings},
                         ensure_ascii=False, indent=1))
        return
    counts = {s: sum(1 for f in findings if f["sev"] == s) for s in _SEV}
    to_fix = [f for f in findings if f["status"] == "NEW" and f["sev"] in (BLOCKER, MAJOR)]
    to_keep = [f for f in findings if f["status"] == "SURVIVED" and f["sev"] in (BLOCKER, MAJOR)]
    minor_rows = [f for f in findings if f["sev"] == MINOR]
    print(f"=== CHECK: {doc} | раунд {round_no}/{max_rounds} | комплект: {', '.join(kit)} ===")
    if skipped:
        print("пропущено: " + "; ".join(skipped))
    print(f"СВОДКА: BLOCKER={counts[BLOCKER]} MAJOR={counts[MAJOR]} MINOR={counts[MINOR]} "
          f"| чинить {len(to_fix)}, принять {len(to_keep)}, снято {len(gone)}")
    print(f"ВЕРДИКТ: {vd} — {why}")

    def dump(title, rows, examples):
        if not rows:
            return
        groups: dict[tuple[str, str], list[dict]] = {}
        for f in rows:
            groups.setdefault((f["check"], f["code"]), []).append(f)
        print(f"\n--- {title} ---")
        ordered = sorted(groups.items(), key=lambda kv: (_SEV.get(kv[1][0]["sev"], 9), kv[0]))
        for (chk, cdc), items in ordered:
            print(f" [{chk}/{cdc}] ×{len(items)}")
            for i in items[:examples]:
                ln = f":{i['line']}" if i.get("line") else ""
                print(f"    {i['status']}{ln} {i['msg'][:110]}")
            if len(items) > examples:
                print(f"    … ещё {len(items) - examples} в этой категории: решай категорию "
                      f"целиком (аргументом или принять), а не поштучно")

    dump("ЧИНИТЬ (BLOCKER/MAJOR)", to_fix, EXAMPLES_PER_GROUP)
    if to_keep:
        dump("ПРИНЯТЬ (пережили раунд правок: третий проход по ним есть цикл)", to_keep, 2)
        print("    Исход: оговорка в тексте документа или снятие категории аргументом — но не правка.")
    if minor_rows:
        buckets: dict[str, int] = {}
        for f in minor_rows:
            key = f"{f['check']}/{f['code']}"
            buckets[key] = buckets.get(key, 0) + 1
        if show_minor:
            print("\n--- MINOR (чинятся только тривиально, не поштучно) ---")
            for f in findings:
                if f["sev"] == MINOR:
                    print(f"    [{f['check']}/{f['code']}:{f.get('line') or '-'}] {f['msg'][:100]}")
        else:
            print("\nMINOR только счётчиком: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(buckets.items())))
    if gone:
        print(f"\nСнято с прошлого прогона: {len(gone)}")
    print("\n" + NEXT_STEP[vd])


def main():
    ap = argparse.ArgumentParser(description="Оркестратор редакционных проверок")
    ap.add_argument("doc")
    ap.add_argument("--spell", action="store_true", help="прогнать орфографию (сеть)")
    ap.add_argument("--allow-send", action="store_true", help="не маскировать ПИИ у spell_ru")
    ap.add_argument("--endpoint", default=None, help="свой LanguageTool для spell_ru")
    ap.add_argument("--calcs", default=None, help="JSON-журнал расчётов")
    ap.add_argument("--expr", default=None, help="одиночное выражение без журнала")
    ap.add_argument("--expect", default=None)
    ap.add_argument("--label", default=None)
    ap.add_argument("--offline", action="store_true", help="ссылки без сети")
    ap.add_argument("--no-links", action="store_true")
    ap.add_argument("--only", default="", help="принудительный набор: lint,links,calcs,spell")
    ap.add_argument("--skip", default="", help="исключить проверки из комплекта")
    ap.add_argument("--internal", action="store_true", help="служебный документ (для lint)")
    ap.add_argument("--asof", default=None)
    ap.add_argument("--max-sentence-words", dest="max_sentence_words", type=int, default=0)
    ap.add_argument("--acronym-whitelist", dest="acronym_whitelist", default="")
    ap.add_argument("--audience-known", dest="audience_known", default="")
    ap.add_argument("--glossary-heading", dest="glossary_heading", default="")
    ap.add_argument("--link-timeout", dest="link_timeout", type=float, default=15.0)
    ap.add_argument("--timeout", type=float, default=180.0, help="на одну проверку")
    ap.add_argument("--max-rounds", dest="max_rounds", type=int, default=2)
    ap.add_argument("--state", default=None, help="каталог состояния (по умолчанию TEMP/kilo)")
    ap.add_argument("--reset", action="store_true", help="новый документ по прежнему пути")
    ap.add_argument("--show-minor", dest="show_minor", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    doc = str(Path(args.doc))
    try:
        text = Path(doc).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError as exc:
        print(f"BLOCKER: документ не прочитан: {exc}")
        return 2

    root = Path(args.state) if args.state else Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "kilo"
    slug = Path(doc).resolve().parent.name or Path(doc).stem
    state_path = root / slug / f"check-{Path(doc).stem}.json"
    state = {"rounds": 0, "fps": {}} if args.reset else load_state(state_path)
    round_no = int(state.get("rounds", 0)) + 1

    only = [s.strip() for s in args.only.split(",") if s.strip()]
    args.skip = [s.strip() for s in args.skip.split(",") if s.strip()]
    bad = [s for s in only + args.skip if s not in KIT_ORDER]
    if bad:
        print(f"BLOCKER: неизвестное имя проверки {bad}: доступны {', '.join(KIT_ORDER)}")
        return 2
    args.only = only
    kit, skipped = pick_kit(args, text)
    if not kit:
        print("BLOCKER: комплект пуст — ни одна проверка не запущена, чистоты нет")
        return 2

    findings: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, len(kit))) as pool:
        futures = {c: pool.submit(run_script, c, build_args(c, args, doc), args.timeout) for c in kit}
        for check, fut in futures.items():
            data, err = fut.result()
            if data is None:
                findings.append({"check": check, "sev": MAJOR, "code": "UNVERIFIED",
                                 "line": 0, "status": "NEW", "occ": 1,
                                 "msg": f"проверка не состоялась: {err}"})
                continue
            for f in unify(check, data):
                f["check"] = check
                findings.append(f)

    findings.sort(key=lambda f: (_SEV.get(f["sev"], 9), f["check"], f["code"], f.get("line") or 0))
    gone = classify(findings, state, round_no)
    state["rounds"] = round_no
    save_state(state_path, state)

    surv_b = [f for f in findings if f["sev"] == BLOCKER and f["status"] == "SURVIVED"]
    open_b = [f for f in findings if f["sev"] == BLOCKER and f["status"] == "NEW"]
    open_m = [f for f in findings if f["sev"] == MAJOR and f["status"] == "NEW"]
    vd, code, why = verdict(surv_b, open_b, open_m, round_no, max(1, args.max_rounds))

    report(doc, round_no, max(1, args.max_rounds), kit, skipped, findings, gone,
           vd, code, why, args.show_minor, args.json)
    return code


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
