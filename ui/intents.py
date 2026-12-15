"""What a chat message asks the Stock Forecasting Agent to DO, as opposed to a question about
the plan (which goes to the Analyst agent).

    decide(message, state) -> Intent(name, ...)       rules only, instant

Rules match clear commands ("build plan", "open the dashboard", "the excel please"). A question
or a negation is never a command: "Which products run out in this plan?" must not start a build.
When a message has a command word but no rule fits, the name is "unsure" and classify() asks
Gemini to pick from the same fixed list; if that fails it is treated as a question. A build is
never started on such a guess: the agent asks first.

Names: build, confirm_no, clear, remove_file, intro, upload_help, use_latest, plans, dashboard,
files, summary, question, unsure.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass


@dataclass
class Intent:
    name: str
    text: str = ""              # the message without its greeting ("Hi, which ..." -> "which ...")
    fmt: str = ""               # files: the format asked for, if any
    stored: bool = False        # build: from the shared stored data, not this chat's files
    file: str = ""              # remove_file: which upload


_HELLO = re.compile(r"^\W*(hi+|hello|hey|hiya|howdy|greetings|good (morning|afternoon|evening))\b( there| team| all| bot)?[\s,.!:;-]*", re.I)
_POLITE = re.compile(r"^(please|pls|kindly|ok(ay)?|great|thanks|thank you|now|then|so|and|also|just|let'?s|"
                     r"(can|could|would|will) you( please| kindly| now)?|i('d| would)? (like|want|need) (you )?to|you can|"
                     r"go ahead and)\b[\s,.!]*", re.I)
_NEG = re.compile(r"\b(don'?t|do not|not yet|never|stop|cancel|hold on|wait|without)\b", re.I)
_ASKS = re.compile(r"^(who|what|whats|what's|when|where|which|why|how|is|are|was|were|will|would|does|do|did|has|have|had|should|if|can|could|may)\b", re.I)

_DET = r"(?:(?:the|a|an|my|our|your|new|updated|latest|me|us|it|full|whole|complete|consolidated|supply|demand|stock|s&op|final|fresh|this|that)\s+)*"
_BUILD = re.compile(r"^(?:re-?)?(?:build|run|start|create|make|generate|redo|refresh|consolidate|prepare|produce)\s+" + _DET
                    + r"(?:plan|consolidation|analysis|agents|forecasts?|pipeline)\b(?P<tail>.*)$", re.I | re.S)
_BUILD_TAIL = re.compile(r"^\s*(?:(?:now|again|please|anyway|first|from|with|using|for|and|based on|on|out of)\b.*)?$", re.I | re.S)
_NOT_BUILD = re.compile(r"%|\bpercent\b|\bdemand\b|\blead time\b|\bservice level\b|\b(excel|pdf|csv|json|ods|report|summary|dashboard|chart)\b", re.I)
_BUILD_BARE = re.compile(r"^(re-?build|re-?run|build|build it|rebuild it|start building|start the build)( it)?( now| again| please)*$", re.I)
_YES = re.compile(r"^(yes|yep|yeah|yup|sure|ok|okay|go|go ahead|do it|run it|proceed|start|continue|confirm(ed)?|generate( it)?|looks good|all good|ready)"
                  r"([\s,.!]+(please|now|go ahead|do it|run it|build it|build|start|build (the )?plan))*$", re.I)
_NO = re.compile(r"^(no|nope|not yet|wait|hold on|cancel|don'?t|do not|stop)\b.{0,40}$", re.I)
_STORED = re.compile(r"\b(stored|current|latest|existing|saved|company|shared|bigquery)\s+(\w+\s+)?(data|sheets|files)\b", re.I)

_CLEAR = re.compile(r"^(clear|remove|delete|reset|discard)\b.{0,25}\b(files?|uploads?|attachments?|everything|all)$", re.I)
_REMOVE = re.compile(r"^(remove|delete|discard|drop)\b", re.I)
_INTRO = re.compile(r"^(help( me)?|start|menu|what can you do( for me)?|what do you do|who are you|what are you|what is this( agent)?|"
                    r"how does (this|it) work|how do i (start|begin|use (this|you))|get(ting)? started|what can i ask( you)?|about)$", re.I)
_UPLOAD_HELP = re.compile(r"^(?:(?:what|which)\b.{0,30}\b(?:upload|files? (?:do you|should i|to)|data do you|columns? (?:do you|are|should)|formats?)\b.*"
                          r"|how (?:do|can|should) i (?:upload|attach|add|send|give)\b.*|where (?:do|can) i upload\b.*"
                          r"|(?:(?:give|send|show|share|get|i need|i want|download)\s+)?" + _DET + r"(?:upload (?:link|page)|templates?|sample files?|example files?)"
                          r"|upload|upload (?:files?|more files?|a file))$", re.I)
_LATEST = re.compile(r"^(use|open|load|show|continue with|go to)\b.{0,15}\b(latest|last|existing|newest|stored)\b.{0,10}\bplan$", re.I)
_PLANS = re.compile(r"^(?:(?:show|list|see|give|what are)\s+)?" + _DET + r"(?:all |previous |earlier |past |other |older )*(?:plans|plan (?:history|versions?)|versions|runs|run history)$", re.I)
_VERB = r"(?:open|show|see|view|give|get|send|share|link|download|export|display|provide|i want|i need|i'd like|where is|where are|can i (?:get|have|see|download)|may i (?:have|see)|do you have|take me to|go to)"
_TO = r"(?:\s+(?:me|us|to|for me))*\s+"
_DASH = re.compile(r"^(?:" + _VERB + _TO + r")?" + _DET + r"(?:dashboard|charts?|graphs?|visuals?)(?:\s+(?:link|url|page|please|again|for (?:the|this|my) plan))*$", re.I)
_FMT_WORD = r"(?:excel|xlsx|spreadsheet|workbook|pdf|csv|json|ods|opendocument|libreoffice)"
_FILE_WORD = r"(?:" + _FMT_WORD + r"|files?|downloads?|documents?|docs?|reports?|artifacts?|outputs?)"
_FILES = re.compile(r"^(?:" + _VERB + r"\b.*\b" + _FILE_WORD + r"\b.*|" + _DET + r"(?:plan |summary |output |downloadable )*" + _FILE_WORD
                    + r"(?:\s+(?:please|link|links|version|format|file|files|again))*|download(?:\s+(?:it|them|all|everything|the plan|the summary))?)$", re.I)
_ABOUT_FILES = re.compile(r"^(?:what(?:'s| is| are| does| do)?|explain|describe|tell me about)\b.{0,25}\b(?:summary (?:doc\w*|pdf|report|file|excel|workbook)|"
                          r"(?:these|those|the|your|output|plan) (?:files|documents|downloads|workbook|excel|csv|pdf|json|ods))\b(?!.{0,30}\b(?:error|wrong|upload|reject))", re.I)
_SUMMARY = re.compile(r"^(?:(?:give|show|send|read|write|get)(?:\s+(?:me|us))?\s+)?" + _DET + r"(?:executive |plan |overall |short |quick )*"
                      r"(?:summary|summarise|summarize|brief|briefing|overview|narrative)(?:\s+(?:of )?(?:the |this |my )?(?:plan|results?))?(?:\s+(?:please|again))*$", re.I)
_HINT = re.compile(r"\b(build|rebuild|re-?run|generate|consolidate|dashboard|charts?|graphs?|download|export|excel|xlsx|spreadsheet|workbook|pdf|csv|json|ods|"
                   r"documents?|files?|upload|attach|template|columns?|formats?|summary|summari[sz]e)\b|\b(create|make|start)\b.{0,20}\bplan\b", re.I)

_FMT = [("xlsx", r"excel|xlsx|spreadsheet|workbook"), ("pdf", r"pdf"), ("csv", r"csv"), ("json", r"json"),
        ("ods", r"ods|opendocument|libreoffice|google sheets?")]


def fmt_of(text: str) -> str:
    for f, pat in _FMT:
        if re.search(rf"\b(?:{pat})\b", text, re.I):
            return f
    return "pdf" if re.search(r"\bsummary (doc\w*|report|file)\b", text, re.I) else ""


def decide(message: str, state: dict | None = None, has_files: bool = False) -> Intent:
    """`has_files`: files came with the message, so "here are my files, build the plan" counts too."""
    state = state or {}
    raw = " ".join(message.replace("\u2019", "'").split())
    if has_files and "?" not in raw and not _NEG.search(raw):
        parts = [p for p in re.split(r"[,.;!]\s*|\s+(?:and|then)\s+", raw) if p.strip()]
        if len(parts) > 1 and any(decide(p).name == "build" for p in parts):
            return Intent("build", raw, stored=bool(_STORED.search(raw)))
    body = _HELLO.sub("", raw, count=1).strip()
    if raw and not body.strip(" .!?,"):
        return Intent("intro", raw)
    cmd = body.rstrip(" .!?,")
    asked = body.rstrip().endswith("?")
    while True:
        nxt = _POLITE.sub("", cmd, count=1)
        if nxt == cmd or not nxt:
            break
        cmd, asked = nxt, False if re.match(r"(can|could|would|will) you", cmd, re.I) else asked
    plain = not asked and not _NEG.search(cmd)
    is_q = bool(_ASKS.match(cmd))

    if state.get("pending") == "build":
        if _YES.match(cmd) or _YES.match(body.rstrip(" .!,")):
            return Intent("build", body)
        if _NO.match(cmd):
            return Intent("confirm_no", body)
    m = _BUILD.match(cmd)
    if plain and not is_q and ((m and _BUILD_TAIL.match(m["tail"]) and not _NOT_BUILD.search(m["tail"])) or _BUILD_BARE.match(cmd)):
        return Intent("build", body, stored=bool(_STORED.search(cmd)))
    if _INTRO.match(cmd):
        return Intent("intro", body)
    if plain and _REMOVE.match(cmd):
        low = cmd.lower()
        for u in state.get("uploads") or []:
            if u["original"].lower() in low or u["original"].rsplit(".", 1)[0].lower() in low:
                return Intent("remove_file", body, file=u["original"])
    if plain and _CLEAR.match(cmd):
        return Intent("clear", body)
    if _UPLOAD_HELP.match(cmd) and not _NEG.search(cmd):
        return Intent("upload_help", body)
    if plain and _LATEST.match(cmd):
        return Intent("use_latest", body)
    if not _NEG.search(cmd):
        if _PLANS.match(cmd):
            return Intent("plans", body)
        if _DASH.match(cmd):
            return Intent("dashboard", body)
        if _ABOUT_FILES.match(cmd) or (len(cmd) <= 120 and _FILES.match(cmd) and "upload" not in cmd.lower()):
            return Intent("files", body, fmt=fmt_of(cmd))
        if _SUMMARY.match(cmd):
            return Intent("summary", body)
    if _HINT.search(cmd) and len(cmd) <= 300:
        return Intent("unsure", body)
    return Intent("question", body)


# --------------------------------------------------------------------------- #
# Gemini, for the messages the rules can't place (and for questions before a plan exists)
# --------------------------------------------------------------------------- #
_CHOICES = {
    "build": "the user tells the assistant to build or rebuild the plan now",
    "files": "the user wants to download or be told about the plan's output files (PDF, Excel, CSV, JSON, ODS)",
    "dashboard": "the user wants the link to the dashboard",
    "summary": "the user wants a short written summary of the whole plan",
    "upload_help": "the user asks what to upload, which columns or formats, or for an upload link or template",
    "clear": "the user tells the assistant to remove the files they uploaded",
    "plans": "the user wants the list of plans made in this chat",
    "question": "anything else: a question about the plan's numbers, the data, how it was made, or a what-if",
}


def enabled() -> bool:
    return os.environ.get("CHAT_LLM", "on").lower() not in ("off", "0", "false")


def gemini(prompt: str, schema: dict | None = None, timeout_s: int = 20, on_text=None) -> str:
    """One short Gemini call (blocking). Raises when Gemini is off or unreachable. `on_text` gets each
    piece of the answer as it is written."""
    if not enabled():
        raise RuntimeError("Gemini is turned off (CHAT_LLM=off)")
    from google import genai
    from google.genai import types
    client = genai.Client(vertexai=True, project=os.environ.get("GEMINI_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT"),
                          location=os.environ.get("GEMINI_LOCATION", "us-central1"),
                          http_options=types.HttpOptions(timeout=timeout_s * 1000))
    conf = {"temperature": 0, "thinking_config": types.ThinkingConfig(thinking_budget=0)}
    if schema:
        conf |= {"response_mime_type": "application/json", "response_schema": schema}
    ask = {"model": os.environ.get("ADK_MODEL", "gemini-2.5-flash"), "contents": prompt, "config": types.GenerateContentConfig(**conf)}
    if on_text is None:
        return (client.models.generate_content(**ask).text or "").strip()
    text = ""
    for part in client.models.generate_content_stream(**ask):
        if part.text:
            text += part.text
            on_text(part.text)
    return text.strip()


def classify(message: str, has_plan: bool, ask=gemini) -> str:
    """One of _CHOICES; "question" whenever it can't be decided."""
    schema = {"type": "OBJECT", "properties": {"intent": {"type": "STRING", "enum": list(_CHOICES)}}, "required": ["intent"]}
    prompt = ("Pick what this chat message to a supply-planning assistant asks for. A message that asks about, or refuses, "
              "an action is not that action. When in doubt choose question.\n"
              + "\n".join(f"- {k}: {v}" for k, v in _CHOICES.items())
              + f"\nA plan {'exists' if has_plan else 'does not exist yet'} in this chat.\nMESSAGE: {json.dumps(message[:500])}")
    try:
        got = json.loads(ask(prompt, schema)).get("intent")
        return got if got in _CHOICES else "question"
    except Exception:  # noqa: BLE001 - no model: treat it as a question
        return "question"
