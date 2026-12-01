import argparse
import csv
import ctypes
import difflib
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_LABEL = "Claude API"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
OLLAMA_BASE = "http://localhost:11434"
DICT_API = "https://api.dictionaryapi.dev/api/v2/entries/en/"
PRICE_IN = 4.0 / 1_000_000
PRICE_OUT = 20.0 / 1_000_000
DATA_DIR = Path(__file__).resolve().parent.parent / "evidence"
RU_RE = re.compile(r"[ыэъёЫЭЪЁ]|\b(как|что|только|нужно|очень|сейчас|когда|тоже|хорошо|если|или|чтобы|потому|всегда|почему|где)\b", re.IGNORECASE)
PREFERRED_MODELS = ["aya-expanse:8b", "gemma2:9b", "qwen2.5:7b"]
FONT = "Segoe UI"


def paths():
    return DATA_DIR / "vocab.json", DATA_DIR / "quiz_log.csv", DATA_DIR / "lookup_log.csv", DATA_DIR / "app.log"


def obj(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


STR = {"type": "string"}
STR_LIST = {"type": "array", "items": STR}

ENTRY_SCHEMA = obj({
    "word": STR,
    "is_valid_word": {"type": "boolean"},
    "suggestion": STR,
    "transcription": STR,
    "part_of_speech": STR,
    "level": {"type": "string", "enum": ["A1", "A2", "B1", "B2", "C1", "C2"]},
    "definition_en": STR,
    "simple_en": STR,
    "examples_en": STR_LIST,
    "synonyms": STR_LIST,
})

TRANSLATE_SCHEMA = obj({"translation_uk": STR_LIST, "texts_uk": STR_LIST})

QUIZ_SCHEMA = obj({
    "questions": {"type": "array", "items": obj({
        "word": STR,
        "type": {"type": "string", "enum": ["translate_to_uk", "translate_to_en", "definition", "fill_gap", "choice"]},
        "question": STR,
        "options": STR_LIST,
        "answer": STR,
    })}
})

GRADE_SCHEMA = obj({
    "results": {"type": "array", "items": obj({
        "index": {"type": "integer"},
        "verdict": {"type": "string", "enum": ["correct", "partial", "wrong"]},
        "feedback_en": STR,
    })},
    "summary_en": STR,
})

UA_RULE = """МОВА: усі переклади, пояснення та приклади — ВИКЛЮЧНО українською літературною мовою.
Російська мова заборонена повністю: жодних російських слів, суржику чи літер ы, э, ъ, ё.
Використовуй українські літери і, ї, є, ґ там, де вони потрібні. Якщо не впевнений у рідкісному перекладі, дай простіший поширений український відповідник."""

LOOKUP_SYSTEM = """You are an English learner's dictionary (like Oxford Learner's) for a Ukrainian student.
For the given English word or phrase return: IPA transcription, part of speech (English, e.g. "verb"), CEFR level, a short learner-dictionary definition_en, simple_en - an explanation in very simple English (A2 level, 1-2 sentences), examples_en - 2 natural example sentences using the word, up to 4 synonyms (other words, not the word itself).
If the word is misspelled or does not exist, set is_valid_word=false and put the correct spelling into suggestion; otherwise suggestion is empty.
If dictionary data is provided, rely on it and do not contradict it. Write everything in English."""

TRANSLATE_SYSTEM = f"""Ти професійний перекладач з англійської на українську.
translation_uk - 1-3 найуживаніші українські відповідники слова. texts_uk - переклад кожного тексту зі списку в тому ж порядку, природною українською.
{UA_RULE}"""

QUIZ_SYSTEM = f"""Ти викладач англійської. Склади тест для українця за списком слів з його словника.
Рівно одне питання на кожне слово зі списку (скільки слів, стільки питань), типи чергуй:
- translate_to_uk: "Перекладіть українською: <word>"; answer — основний український переклад;
- translate_to_en: "Перекладіть англійською: <українське слово>"; answer — англійське слово;
- definition: "Яке слово має таке значення: <англ. визначення>?"; answer — саме слово;
- fill_gap: англійське речення з пропуском ___; answer — слово в потрібній формі;
- choice: питання з 4 варіантами в options (без літер A/B/C/D), answer точно збігається з одним із options.
Для всіх типів, крім choice, options — порожній список. Не підказуй відповідь у тексті питання.
{UA_RULE}"""

GRADE_SYSTEM = """You grade a Ukrainian student's answers in an English vocabulary test. The student translated English words into Ukrainian.
correct - a correct translation or an acceptable synonym; partial - close but with a mistake (spelling, wrong form, imprecise meaning); wrong - incorrect or empty.
For each answer give feedback_en: one short simple English sentence (what is right and a tip to remember). summary_en: 2 short sentences - overall result and advice.
Be strict: an unrelated word is always wrong."""


def log_error(text):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with paths()[3].open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
    except OSError:
        pass


class Usage:
    def __init__(self):
        self.tin = 0
        self.tout = 0
        self.model = ""

    @property
    def cost(self):
        return self.tin * PRICE_IN + self.tout * PRICE_OUT if self.model.startswith("claude") else 0.0


def http_json(url, payload=None, timeout=5):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 vocab-app"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def ollama_running():
    try:
        http_json(OLLAMA_BASE + "/api/tags", timeout=2)
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def find_ollama():
    exe = shutil.which("ollama")
    if exe:
        return exe
    for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", "")):
        p = Path(base) / "Programs" / "Ollama" / "ollama.exe" if base else None
        if p and p.exists():
            return str(p)
        p = Path(base) / "Ollama" / "ollama.exe" if base else None
        if p and p.exists():
            return str(p)
    return None


def start_ollama():
    if ollama_running():
        return True
    exe = find_ollama()
    if not exe:
        return False
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen([exe, "serve"], creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        if ollama_running():
            return True
        time.sleep(0.5)
    return False


def ollama_models():
    return [m["name"] for m in http_json(OLLAMA_BASE + "/api/tags")["models"]]


def pull_model(name, progress):
    req = urllib.request.Request(OLLAMA_BASE + "/api/pull", data=json.dumps({"model": name, "stream": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3600) as r:
        for line in r:
            d = json.loads(line)
            if d.get("total") and d.get("completed"):
                progress(f"Завантаження {name}: {d['completed'] / d['total']:.0%}")
            elif d.get("status"):
                progress(f"{name}: {d['status']}")


def warm_up(name):
    http_json(OLLAMA_BASE + "/api/generate", {"model": name, "prompt": "", "keep_alive": "30m"}, timeout=300)


def call_claude(system, user, schema, usage):
    import anthropic

    client = anthropic.Anthropic()
    msg = client.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16000,
        system=system,
        thinking={"type": "adaptive"},
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=[{"role": "user", "content": user}],
    )
    if msg.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"stop_reason={msg.stop_reason}")
    usage.tin += msg.usage.input_tokens
    usage.tout += msg.usage.output_tokens
    usage.model = msg.model
    return json.loads(next(b.text for b in msg.content if b.type == "text"))


def call_ollama(model, system, user, schema, usage):
    payload = {
        "model": model,
        "stream": False,
        "format": schema,
        "keep_alive": "30m",
        "options": {"temperature": 0.2, "num_predict": 2000},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    try:
        data = http_json(OLLAMA_BASE + "/api/chat", payload, timeout=180)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(f"модель {model} не завантажена") from e
        raise
    usage.tin += data.get("prompt_eval_count", 0)
    usage.tout += data.get("eval_count", 0)
    usage.model = model
    return json.loads(data["message"]["content"])


class Engine:
    def __init__(self):
        self.model = None
        self.last_error = ""
        self.ready = threading.Event()

    def ask(self, system, user, schema, usage):
        self.ready.wait(90)
        if not self.model:
            self.last_error = "модель не вибрана"
            return None
        try:
            if self.model == CLAUDE_LABEL:
                return call_claude(system, user, schema, usage)
            return call_ollama(self.model, system, user, schema, usage)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            log_error(f"{self.model}: {self.last_error}")
            return None


def fetch_dictionary(word):
    try:
        data = http_json(DICT_API + urllib.parse.quote(word.lower()), timeout=6)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    e = data[0]
    meanings = []
    for m in e.get("meanings", [])[:3]:
        defs = [d["definition"] for d in m.get("definitions", [])[:2]]
        meanings.append({"part_of_speech": m.get("partOfSpeech", ""), "definitions": defs, "synonyms": m.get("synonyms", [])[:4]})
    phon = e.get("phonetic") or next((p["text"] for p in e.get("phonetics", []) if p.get("text")), "")
    return {"word": e.get("word", word), "phonetic": phon, "meanings": meanings}


def entry_from_dictionary(d):
    m = d["meanings"][0] if d["meanings"] else {"part_of_speech": "", "definitions": [""], "synonyms": []}
    return {
        "word": d["word"], "is_valid_word": True, "suggestion": "", "transcription": d["phonetic"],
        "part_of_speech": m["part_of_speech"], "level": "",
        "definition_en": m["definitions"][0] if m["definitions"] else "", "simple_en": "",
        "examples_en": [], "synonyms": m["synonyms"],
    }


GOOGLE_URL = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=uk&"
POS_UK = {"noun": "іменник", "verb": "дієслово", "adjective": "прикметник", "adverb": "прислівник", "pronoun": "займенник",
          "preposition": "прийменник", "conjunction": "сполучник", "interjection": "вигук", "phrase": "фраза", "abbreviation": "скорочення"}


def google_raw(text, with_dict=False):
    q = urllib.parse.urlencode([("dt", "t")] + ([("dt", "bd")] if with_dict else []) + [("q", text)])
    return http_json(GOOGLE_URL + q, timeout=8)


def google_translate(text):
    if not text.strip():
        return ""
    return "".join(seg[0] for seg in google_raw(text)[0] if seg and seg[0])


def google_word(word, pos=""):
    data = google_raw(word, with_dict=True)
    main = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
    ranked = []
    allc = []
    for block in data[1] or []:
        block_pos = block[0]
        for item in block[2]:
            term, back = item[0], [b.lower() for b in item[1]]
            allc.append(term)
            rank = back.index(word.lower()) if word.lower() in back else 99
            bonus = 0 if not pos or block_pos == pos.lower() else 5
            ranked.append((rank + bonus, term))
    ranked.sort(key=lambda x: x[0])
    best = [main] if main and main.lower() != word.lower() else []
    for r, t in ranked:
        if r <= 2 and t not in best:
            best.append(t)
    return {"main": best[:3], "all": list(dict.fromkeys(best + allc))}


def russian_parts(entry):
    texts = entry["translation_uk"] + [entry.get("explanation_uk", "")] + [x["uk"] for x in entry["examples"]]
    return [t for t in texts if RU_RE.search(t)]


def load_vocab():
    p = paths()[0]
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_vocab(vocab):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    paths()[0].write_text(json.dumps(vocab, ensure_ascii=False, indent=2), encoding="utf-8")


def append_csv(path, row):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    if not new:
        with path.open(encoding="utf-8") as f:
            reader = csv.DictReader(f)
            old_rows = list(reader)
            header = reader.fieldnames or []
        if header != list(row):
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(row), extrasaction="ignore")
                w.writeheader()
                w.writerows(old_rows)
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def add_ukrainian(engine, raw, usage):
    texts = [raw["simple_en"] or raw["definition_en"]] + raw["examples_en"]
    try:
        g = google_word(raw["word"], raw["part_of_speech"])
        uk = [google_translate(t) for t in texts]
        return g["main"], g["all"], uk, "Google Translate", ""
    except Exception as e:
        log_error(f"google: {type(e).__name__}: {e}")
    user = json.dumps({"word": raw["word"], "texts": texts}, ensure_ascii=False)
    tr = engine.ask(TRANSLATE_SYSTEM, user, TRANSLATE_SCHEMA, usage)
    if not tr:
        return [], [], [""] * len(texts), "", "Переклад недоступний (немає інтернету та AI)."
    if any(RU_RE.search(t) for t in tr["translation_uk"] + tr["texts_uk"]):
        retry = engine.ask(TRANSLATE_SYSTEM, user + "\nНе використовуй російських слів!", TRANSLATE_SCHEMA, usage)
        tr = retry or tr
    words = [t for t in tr["translation_uk"] if not RU_RE.search(t)]
    uk = (tr["texts_uk"] + [""] * len(texts))[:len(texts)]
    return words, words, uk, engine.model, "⚠ Google недоступний: переклад зробила локальна модель, можливі неточності."


def lookup_word(engine, word):
    usage = Usage()
    t0 = time.time()
    dict_data = fetch_dictionary(word)
    user = f"Word: {word}"
    if dict_data:
        user += f"\n\nDictionary data (dictionaryapi.dev):\n{json.dumps(dict_data, ensure_ascii=False)}"
    raw = engine.ask(LOOKUP_SYSTEM, user, ENTRY_SCHEMA, usage)
    warning = ""
    if raw is None:
        if not dict_data:
            return None, f"Слово не знайдено. {engine.last_error}"
        raw = entry_from_dictionary(dict_data)
        warning = f"AI недоступний ({engine.last_error}): показано дані словника."
    if not raw["is_valid_word"]:
        return raw, ""
    words, candidates, uk, tr_source, tr_warn = add_ukrainian(engine, raw, usage)
    warning = warning or tr_warn
    entry = {
        "word": raw["word"], "is_valid_word": True, "suggestion": "", "transcription": raw["transcription"],
        "part_of_speech": ", ".join(POS_UK.get(x.strip().lower(), x.strip()) for x in raw["part_of_speech"].split(",")), "level": raw["level"],
        "translation_uk": words, "uk_candidates": candidates, "definition_en": raw["definition_en"],
        "simple_en": raw["simple_en"], "explanation_uk": uk[0],
        "examples": [{"en": en, "uk": u} for en, u in zip(raw["examples_en"], uk[1:])],
        "synonyms": raw["synonyms"],
    }
    append_csv(paths()[2], {
        "time": datetime.now().isoformat(timespec="seconds"), "word": word, "source": usage.model or "dictionaryapi",
        "translation": tr_source, "dict_found": bool(dict_data), "seconds": round(time.time() - t0, 1),
        "cost_usd": round(usage.cost, 5),
    })
    return entry, warning


def pick_words(vocab, n):
    words = list(vocab.values())
    weights = [max(0.3, 1 + 2 * w["stats"]["wrong"] - 0.5 * w["stats"]["correct"]) for w in words]
    chosen = []
    while words and len(chosen) < n:
        i = random.choices(range(len(words)), weights=weights)[0]
        chosen.append(words.pop(i))
        weights.pop(i)
    return chosen


def meaning(e):
    return e["translation_uk"][0] if e["translation_uk"] else e["definition_en"]


def offline_quiz(words, vocab):
    pool = [meaning(e) for e in vocab.values()]
    qs = []
    for w in words:
        right = meaning(w)
        others = sorted(set(pool) - {right})
        opts = random.sample(others, k=min(3, len(others))) + [right]
        random.shuffle(opts)
        qs.append({"word": w["word"], "type": "choice", "question": f"Що означає «{w['word']}»?", "options": opts, "answer": right})
    return qs


def normalize(s):
    return s.strip().lower().strip(".!?,;\"'")


def strip_letter(s):
    return re.sub(r"^\s*[A-Da-d1-4][.)]\s+", "", s).strip()


def clean_questions(raw, words):
    by_key = {w["word"].lower(): w for w in words}
    seen = set()
    result = []
    for q in raw:
        key = q["word"].lower()
        if key not in by_key or key in seen:
            continue
        seen.add(key)
        w = by_key[key]
        q["word"] = w["word"]
        q["options"] = [strip_letter(o) for o in q["options"]]
        q["answer"] = strip_letter(q["answer"])
        if q["options"] and normalize(q["answer"]) not in [normalize(o) for o in q["options"]]:
            q["options"] = []
        if q["type"] in ("definition", "translate_to_en") and not q["options"]:
            q["answer"] = w["word"]
        if q["type"] == "fill_gap" and not normalize(q["answer"]).startswith(stem(w["word"])):
            q["answer"] = w["word"]
        if w["word"].lower() in q["question"].lower() and q["type"] in ("definition", "translate_to_en", "fill_gap"):
            continue
        if q["type"] == "definition" and not q["options"] and w["definition_en"]:
            q["question"] = f"Яке слово має таке значення: {w['definition_en']}"
            q["answer"] = w["word"]
        if q["type"] == "fill_gap" and not q["options"]:
            gap = make_gap(w)
            if gap:
                q["question"], q["answer"] = gap
        if q["type"] == "translate_to_uk":
            q["question"] = f"Перекладіть українською: {w['word']}"
        if q["type"] == "translate_to_en" and w["translation_uk"]:
            q["question"] = f"Перекладіть англійською: {w['translation_uk'][0]}"
        q["accepted"] = w["translation_uk"] + w.get("uk_candidates", []) if q["type"] == "translate_to_uk" else [w["word"]]
        result.append(q)
    return result


def make_gap(w):
    pattern = re.compile(r"\b(" + re.escape(stem(w["word"])) + r"\w*)\b", re.IGNORECASE)
    for ex in w.get("examples", []):
        m = pattern.search(ex["en"])
        if m:
            return f"Встав пропущене слово: {pattern.sub('___', ex['en'], count=1)}", m.group(1)
    return None


def stem(word):
    w = word.lower()
    return w[:max(3, len(w) - 2)]


def similar(a, b):
    return difflib.SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def make_quiz(engine, vocab, n):
    words = pick_words(vocab, n)
    usage = Usage()
    payload = [{"word": w["word"], "translation_uk": w["translation_uk"], "definition_en": w["definition_en"]} for w in words]
    data = engine.ask(QUIZ_SYSTEM, json.dumps(payload, ensure_ascii=False), QUIZ_SCHEMA, usage)
    questions = clean_questions(data["questions"], words) if data else []
    if questions:
        covered = {q["word"].lower() for q in questions}
        missing = [w for w in words if w["word"].lower() not in covered]
        questions += offline_quiz(missing, vocab)
        random.shuffle(questions)
        return questions, usage, True
    return offline_quiz(words, vocab), usage, False


def to_uk(text):
    try:
        return google_translate(text)
    except Exception:
        return text


def grade_quiz(engine, questions, answers, usage, ai_used):
    verdicts = {}
    to_grade = []
    for i, (q, a) in enumerate(zip(questions, answers)):
        accepted = [q["answer"]] + q.get("accepted", [])
        best = max(similar(a, x) for x in accepted) if a.strip() else 0
        english = q["type"] in ("definition", "translate_to_en", "fill_gap") and not q["options"]
        if best == 1:
            verdicts[i] = ("correct", "")
        elif q["options"] or not a.strip() or a.strip().isdigit():
            verdicts[i] = ("wrong", "")
        elif english:
            if normalize(a).startswith(stem(q["word"])):
                verdicts[i] = ("correct", "інша граматична форма слова — зараховано")
            else:
                verdicts[i] = ("partial" if best > 0.75 else "wrong", "схоже, але з помилкою в написанні" if best > 0.75 else "")
        elif not ai_used:
            verdicts[i] = ("partial" if best > 0.8 else "wrong", "")
        else:
            to_grade.append({"index": i, "question": q["question"], "expected": ", ".join(dict.fromkeys(accepted)), "student": a})
    summary = ""
    if to_grade:
        g = engine.ask(GRADE_SYSTEM, json.dumps(to_grade, ensure_ascii=False), GRADE_SCHEMA, usage)
        if g:
            for r in g["results"]:
                if r["index"] in {t["index"] for t in to_grade}:
                    verdicts[r["index"]] = (r["verdict"], to_uk(r["feedback_en"]))
            summary = to_uk(g["summary_en"])
        for t in to_grade:
            verdicts.setdefault(t["index"], ("wrong", "не вдалося перевірити AI"))
    return verdicts, summary


class App:
    def __init__(self, root, args):
        self.root = root
        self.args = args
        self.engine = Engine()
        self.vocab = load_vocab()
        self.q = queue.Queue()
        self.current = None
        self.questions = []
        self.answers = []
        self.quiz_usage = None
        self.quiz_ai = False
        self.quiz_t0 = 0
        root.title("AI-словник англійської")
        k = max(1.0, root.winfo_fpixels("1i") / 96)
        root.geometry(f"{int(900 * k)}x{int(680 * k)}")
        root.minsize(int(700 * k), int(500 * k))
        self.build_style()
        self.build_ui()
        self.refresh_vocab()
        self.root.after(100, self.poll)
        self.set_status("Запускаю Ollama…")
        self.run_bg(self.init_backend, self.on_backend)

    def build_style(self):
        s = ttk.Style()
        if "vista" in s.theme_names():
            s.theme_use("vista")
        s.configure(".", font=(FONT, 10))
        s.configure("Big.TButton", font=(FONT, 11), padding=6)
        s.configure("Treeview", rowheight=26)

    def build_ui(self):
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self.build_search()
        self.build_dict()
        self.build_quiz()
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=8, pady=6)
        self.status = ttk.Label(bar, text="")
        self.status.pack(side="left")
        self.model_var = tk.StringVar()
        self.model_box = ttk.Combobox(bar, textvariable=self.model_var, state="readonly", width=24)
        self.model_box.pack(side="right")
        self.model_box.bind("<<ComboboxSelected>>", self.on_model_change)
        ttk.Label(bar, text="Модель:").pack(side="right", padx=4)

    def build_search(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="  🔍 Пошук  ")
        top = ttk.Frame(f)
        top.pack(fill="x")
        self.word_var = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.word_var, font=(FONT, 14))
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda _: self.search())
        e.focus()
        self.search_btn = ttk.Button(top, text="Знайти", style="Big.TButton", command=self.search)
        self.search_btn.pack(side="left", padx=(8, 0))
        self.add_btn = ttk.Button(top, text="➕ Додати в словник", style="Big.TButton", command=self.add_current, state="disabled")
        self.add_btn.pack(side="left", padx=(8, 0))
        self.warn = ttk.Label(f, text="", foreground="#b45309")
        self.warn.pack(fill="x", pady=(6, 0))
        self.card = self.make_text(f)

    def build_dict(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="  📚 Мій словник  ")
        cols = ("word", "tr", "level", "ok", "bad")
        self.tree = ttk.Treeview(f, columns=cols, show="headings")
        for c, t, w in zip(cols, ("Слово", "Переклад", "Рівень", "✔", "✘"), (160, 380, 70, 50, 50)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c in ("word", "tr") else "center")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda _: self.show_selected())
        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=(6, 0))
        self.count_lbl = ttk.Label(bottom, text="")
        self.count_lbl.pack(side="left")
        ttk.Button(bottom, text="Видалити", command=self.delete_selected).pack(side="right")
        ttk.Button(bottom, text="Показати", command=self.show_selected).pack(side="right", padx=6)

    def build_quiz(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="  📝 Тест  ")
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="Кількість слів:").pack(side="left")
        self.n_var = tk.IntVar(value=self.args.quiz_size)
        ttk.Spinbox(top, from_=2, to=30, textvariable=self.n_var, width=5).pack(side="left", padx=6)
        self.start_btn = ttk.Button(top, text="Почати тест", style="Big.TButton", command=self.start_quiz)
        self.start_btn.pack(side="left", padx=6)
        self.progress_lbl = ttk.Label(top, text="")
        self.progress_lbl.pack(side="right")
        self.qframe = ttk.Frame(f, padding=(0, 12))
        self.qframe.pack(fill="x")
        self.q_lbl = ttk.Label(self.qframe, text="", font=(FONT, 13), wraplength=780, justify="left")
        self.q_lbl.pack(anchor="w")
        self.opts_frame = ttk.Frame(self.qframe)
        self.opts_frame.pack(anchor="w", pady=6)
        self.opt_var = tk.StringVar()
        self.ans_var = tk.StringVar()
        self.ans_entry = ttk.Entry(self.qframe, textvariable=self.ans_var, font=(FONT, 13))
        self.ans_entry.bind("<Return>", lambda _: self.submit_answer())
        self.answer_btn = ttk.Button(self.qframe, text="Відповісти", style="Big.TButton", command=self.submit_answer)
        self.result = self.make_text(f)

    def make_text(self, parent):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=(8, 0))
        t = tk.Text(frame, wrap="word", font=(FONT, 11), relief="flat", padx=12, pady=10, bg="#fafafa", state="disabled", height=8)
        sb = ttk.Scrollbar(frame, command=t.yview)
        t.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        t.tag_configure("title", font=(FONT, 18, "bold"))
        t.tag_configure("muted", foreground="#6b7280")
        t.tag_configure("label", font=(FONT, 11, "bold"))
        t.tag_configure("tr", font=(FONT, 13), foreground="#1d4ed8")
        t.tag_configure("ok", foreground="#15803d")
        t.tag_configure("partial", foreground="#b45309")
        t.tag_configure("bad", foreground="#b91c1c")
        return t

    def write(self, t, parts):
        t.configure(state="normal")
        t.delete("1.0", "end")
        for text, tag in parts:
            t.insert("end", text, tag)
        t.configure(state="disabled")

    def set_status(self, text):
        self.status.configure(text=text)

    def run_bg(self, fn, done):
        def work():
            try:
                res = fn()
            except Exception as e:
                log_error(traceback.format_exc())
                res = e
            self.q.put((done, res))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        while not self.q.empty():
            done, res = self.q.get()
            done(res)
        self.root.after(100, self.poll)

    def bg_status(self, text):
        self.q.put((self.set_status, text))

    def init_backend(self):
        running = start_ollama()
        models = ollama_models() if running else []
        return running, models

    def on_backend(self, res):
        if isinstance(res, Exception):
            res = (False, [])
        running, models = res
        options = list(models)
        if os.environ.get("ANTHROPIC_API_KEY"):
            options.append(CLAUDE_LABEL)
        self.model_box["values"] = options
        if running and not models:
            if messagebox.askyesno("Модель", f"В Ollama немає моделей.\nЗавантажити {DEFAULT_OLLAMA_MODEL} (~4.7 ГБ)?"):
                self.run_bg(self.pull_default, self.on_backend)
                return
        if not options:
            self.engine.ready.set()
            self.set_status("⚠ Ollama не знайдено. Працює лише англійський словник і простий тест.")
            return
        pref = self.args.model if self.args.model in options else next((m for m in PREFERRED_MODELS if m in options), options[0])
        self.model_var.set(pref)
        self.on_model_change()

    def pull_default(self):
        pull_model(DEFAULT_OLLAMA_MODEL, self.bg_status)
        return True, ollama_models()

    def on_model_change(self, _=None):
        self.engine.model = self.model_var.get()
        self.engine.ready.set()
        if self.engine.model == CLAUDE_LABEL:
            self.set_status("✓ Готово: Claude API")
            return
        self.set_status(f"Завантажую {self.engine.model} у пам'ять…")
        name = self.engine.model
        self.run_bg(lambda: warm_up(name), lambda r: self.set_status(
            f"⚠ {name}: {r}" if isinstance(r, Exception) else f"✓ Готово: Ollama · {name}"))

    def search(self):
        word = self.word_var.get().strip()
        if not word:
            return
        key = word.lower()
        if key in self.vocab:
            self.show_entry(self.vocab[key], "Це слово вже є у твоєму словнику.")
            return
        self.search_btn.configure(state="disabled")
        self.add_btn.configure(state="disabled", text="➕ Додати в словник")
        self.warn.configure(text="")
        self.write(self.card, [(f"⏳ Шукаю «{word}»…", "muted")])
        self.set_status("Модель пише статтю, Google перекладає…")
        t0 = time.time()
        self.run_bg(lambda: lookup_word(self.engine, word), lambda r: self.on_lookup(r, time.time() - t0))

    def on_lookup(self, res, secs):
        self.search_btn.configure(state="normal")
        if isinstance(res, Exception):
            self.write(self.card, [(f"Помилка: {res}", "bad")])
            return
        entry, warning = res
        if entry is None:
            self.write(self.card, [(warning, "bad")])
            return
        if not entry["is_valid_word"]:
            self.current = None
            sug = entry["suggestion"]
            self.write(self.card, [("Схоже, такого слова немає.\n", "bad"), (f"Можливо, ти мав на увазі: {sug}" if sug else "", "label")])
            if sug:
                self.word_var.set(sug)
            return
        self.show_entry(entry, warning)
        self.add_btn.configure(state="normal")
        self.set_status(f"✓ Знайдено за {secs:.0f} с · {self.engine.model}")

    def show_entry(self, e, warning=""):
        self.current = e
        self.nb.select(0)
        self.warn.configure(text=warning)
        in_vocab = e["word"].lower() in self.vocab
        self.add_btn.configure(state="disabled" if in_vocab else "normal", text="✓ Уже в словнику" if in_vocab else "➕ Додати в словник")
        meta = ", ".join(x for x in (e["part_of_speech"], e["level"]) if x)
        parts = [(e["word"], "title"), (f"   {e['transcription']}   ", "muted"), (f"{meta}\n\n", "muted")]
        if e["translation_uk"]:
            parts += [("Переклад: ", "label"), (", ".join(e["translation_uk"]) + "\n\n", "tr")]
        parts += [("Meaning: ", "label"), (e["definition_en"] + "\n\n", "")]
        if e.get("explanation_uk"):
            parts += [("Простими словами: ", "label"), (e["explanation_uk"] + "\n", "")]
            if e.get("simple_en"):
                parts.append((e["simple_en"] + "\n", "muted"))
            parts.append(("\n", ""))
        if e["examples"]:
            parts.append(("Приклади:\n", "label"))
            for ex in e["examples"]:
                parts += [(f"  • {ex['en']}\n", ""), (f"    {ex['uk']}\n", "muted")]
            parts.append(("\n", ""))
        syn = [x for x in dict.fromkeys(e["synonyms"]) if x.lower() != e["word"].lower()]
        if syn:
            parts += [("Синоніми: ", "label"), (", ".join(syn) + "\n", "")]
        st = e.get("stats")
        if st:
            parts.append((f"\nСтатистика в тестах: ✔ {st['correct']}   ✘ {st['wrong']}", "muted"))
        self.write(self.card, parts)

    def add_current(self):
        if not self.current:
            return
        e = dict(self.current)
        e["added"] = datetime.now().isoformat(timespec="seconds")
        e["stats"] = {"correct": 0, "wrong": 0, "last_tested": ""}
        self.vocab[e["word"].lower()] = e
        save_vocab(self.vocab)
        self.refresh_vocab()
        self.add_btn.configure(state="disabled", text="✓ Уже в словнику")
        self.set_status(f"Додано «{e['word']}». У словнику {len(self.vocab)} слів.")

    def refresh_vocab(self):
        self.tree.delete(*self.tree.get_children())
        for k, e in sorted(self.vocab.items()):
            st = e["stats"]
            self.tree.insert("", "end", iid=k, values=(e["word"], ", ".join(e["translation_uk"][:3]), e["level"], st["correct"], st["wrong"]))
        self.count_lbl.configure(text=f"Слів у словнику: {len(self.vocab)}")

    def show_selected(self):
        sel = self.tree.selection()
        if sel:
            self.show_entry(self.vocab[sel[0]])

    def delete_selected(self):
        sel = self.tree.selection()
        if sel and messagebox.askyesno("Видалити", f"Видалити «{self.vocab[sel[0]]['word']}»?"):
            self.vocab.pop(sel[0])
            save_vocab(self.vocab)
            self.refresh_vocab()

    def start_quiz(self):
        if len(self.vocab) < 2:
            messagebox.showinfo("Тест", "Додай хоча б 2 слова у словник.")
            return
        self.start_btn.configure(state="disabled")
        self.write(self.result, [("⏳ AI складає тест…", "muted")])
        self.q_lbl.configure(text="")
        self.quiz_t0 = time.time()
        n = max(2, min(30, self.n_var.get()))
        self.run_bg(lambda: make_quiz(self.engine, self.vocab, n), self.on_quiz)

    def on_quiz(self, res):
        if isinstance(res, Exception):
            self.start_btn.configure(state="normal")
            self.write(self.result, [(f"Помилка: {res}", "bad")])
            return
        self.questions, self.quiz_usage, self.quiz_ai = res
        self.answers = []
        note = "" if self.quiz_ai else f"AI недоступний ({self.engine.last_error}): простий тест з вибором.\n"
        self.write(self.result, [(note, "partial")])
        self.show_question()

    def show_question(self):
        i = len(self.answers)
        q = self.questions[i]
        self.progress_lbl.configure(text=f"Питання {i + 1} / {len(self.questions)}")
        self.q_lbl.configure(text=q["question"])
        for w in self.opts_frame.winfo_children():
            w.destroy()
        self.ans_entry.pack_forget()
        self.answer_btn.pack_forget()
        self.opt_var.set("")
        self.ans_var.set("")
        if q["options"]:
            for o in q["options"]:
                ttk.Radiobutton(self.opts_frame, text=o, value=o, variable=self.opt_var).pack(anchor="w", pady=2)
        else:
            self.ans_entry.pack(fill="x", pady=4)
            self.ans_entry.focus()
        self.answer_btn.pack(anchor="w", pady=6)

    def submit_answer(self):
        if not self.questions or len(self.answers) >= len(self.questions):
            return
        q = self.questions[len(self.answers)]
        self.answers.append(self.opt_var.get() if q["options"] else self.ans_var.get())
        if len(self.answers) < len(self.questions):
            self.show_question()
            return
        self.answer_btn.configure(state="disabled")
        self.write(self.result, [("⏳ Перевіряю відповіді…", "muted")])
        self.run_bg(lambda: grade_quiz(self.engine, self.questions, self.answers, self.quiz_usage, self.quiz_ai), self.on_graded)

    def on_graded(self, res):
        self.answer_btn.configure(state="normal")
        self.start_btn.configure(state="normal")
        for w in self.opts_frame.winfo_children():
            w.destroy()
        self.ans_entry.pack_forget()
        self.answer_btn.pack_forget()
        self.q_lbl.configure(text="")
        self.progress_lbl.configure(text="")
        if isinstance(res, Exception):
            self.write(self.result, [(f"Помилка: {res}", "bad")])
            return
        verdicts, summary = res
        marks = {"correct": ("✔", "ok", 1), "partial": ("≈", "partial", 0.5), "wrong": ("✘", "bad", 0)}
        score = 0.0
        lines = []
        now = datetime.now().isoformat(timespec="seconds")
        for i, q in enumerate(self.questions):
            v, fb = verdicts[i]
            mark, tag, pts = marks[v]
            score += pts
            lines += [(f"{mark} {q['word']}\n", tag), (f"    Питання: {q['question']}\n", "muted"),
                      (f"    Твоя відповідь: {self.answers[i] or '—'}   ·   Правильна: {q['answer']}\n", ""),
                      (f"    {fb}\n" if fb else "", "muted"), ("\n", "")]
            e = self.vocab.get(q["word"].lower())
            if e:
                e["stats"]["correct" if v == "correct" else "wrong"] += 1
                e["stats"]["last_tested"] = now
        save_vocab(self.vocab)
        self.refresh_vocab()
        pct = score / len(self.questions)
        head = [(f"Результат: {score:g} / {len(self.questions)}  ({pct:.0%})\n", "title")]
        if summary:
            head.append((summary + "\n\n", ""))
        self.write(self.result, head + [("\n", "")] + lines)
        append_csv(paths()[1], {
            "time": now, "model": self.quiz_usage.model or "offline", "questions": len(self.questions),
            "score": score, "percent": round(pct, 3), "words": " ".join(q["word"] for q in self.questions),
            "seconds": round(time.time() - self.quiz_t0, 1), "cost_usd": round(self.quiz_usage.cost, 5),
        })


def hide_own_console():
    if os.name != "nt":
        return
    try:
        k32 = ctypes.windll.kernel32
        buf = (ctypes.c_uint * 8)()
        if k32.GetConsoleProcessList(buf, 8) <= 2:
            ctypes.windll.user32.ShowWindow(k32.GetConsoleWindow(), 0)
    except (AttributeError, OSError):
        pass


def main():
    global DATA_DIR
    ap = argparse.ArgumentParser(description="Англо-український AI-словник з тестами")
    ap.add_argument("--model", help="модель Ollama (за замовчуванням найкраща з встановлених)")
    ap.add_argument("-n", "--quiz-size", type=int, default=5)
    ap.add_argument("--data", help="папка для словника й логів (за замовчуванням ../evidence)")
    ap.add_argument("--console", action="store_true", help="не ховати вікно консолі")
    args = ap.parse_args()
    if args.data:
        DATA_DIR = Path(args.data)
    if not args.console:
        hide_own_console()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    root.report_callback_exception = lambda *a: log_error("".join(traceback.format_exception(*a)))
    App(root, args)
    root.mainloop()


if __name__ == "__main__":
    main()
