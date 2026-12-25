import json
import logging
import re
import time

import requests

from . import calllog, decision, prompts as prompt_files, scenarios, study
from .validate import ValidationError, validate

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
MAX_TRIES = 5  # models attempted per pick before giving up
SIGNALS = {"pre-bull", "pre-bear", "neutral"}

log = logging.getLogger(__name__)


class AIError(Exception):
    """Backend call failed or reply didn't match the verdict schema."""


class AIAuthError(AIError):
    """401/402/403: key expired, no credits or forbidden. Every model would fail the same way, so don't roll."""


def rounded(d):
    """4-decimal floats in prompts: fewer tokens, well inside the validator's 1% tolerance."""
    return {k: round(v, 4) if isinstance(v, float) else v for k, v in d.items()}


def build_prompt(pick, prompts="a"):
    s = pick["snapshot"]
    data = json.dumps({"fundamentals": rounded(s["fundamentals"]), "technicals": rounded(s["technicals"])}, indent=1)
    why = json.loads(prompt_files.load("why.json", prompts))
    why = why[pick.get("trigger") if pick.get("trigger") in why else "rsi_ma"].format(**(pick.get("why") or {}))
    st = pick.get("study")
    return (prompt_files.load("analysis", prompts).format(ticker=pick["ticker"], signal=pick["signal"], why=why,
                                                          source=s["source"], data=data,
                                                          indicators=prompt_files.load("indicators", prompts),
                                                          backtest=study.strategy_text(st) if st else "not available",
                                                          news=pick.get("news") or "not available")
            + scenarios.prompt_block(pick, prompts))


OPPOSITE = {"pre-bull": "pre-bear", "pre-bear": "pre-bull"}
ACTIONS = {"keep", "reverse", "none"}


def review_prompt(pick, verdict, dec, prompts="a"):
    s, st = pick["snapshot"], pick.get("study")
    data = json.dumps({"fundamentals": rounded(s["fundamentals"]), "technicals": rounded(s["technicals"])}, indent=1)
    first = {k: verdict[k] for k in ("signal", "confidence", "reasoning") if k in verdict}
    judged = {"question": dec.get("question"), "trade": dec.get("target"), "probability_yes": round(dec["probability"], 4),
              "chance_base_rate": (dec.get("target") or {}).get("chance_base_rate"),
              "break_even": (dec.get("target") or {}).get("break_even"), "answer": "yes" if dec["answer"] else "no"}
    return prompt_files.load("review", prompts).format(
        ticker=pick["ticker"], source=s["source"], data=data, indicators=prompt_files.load("indicators", prompts),
        backtest=study.strategy_text(st) if st else "not available", news=pick.get("news") or "not available",
        first=json.dumps(first, indent=1), decision=json.dumps(judged, indent=1))


def parse_final(text, first_signal):
    """Review reply: action must agree with the signal it claims (keep = same, reverse = opposite, none = neutral)."""
    v = parse_verdict(text)
    action = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())).get("action")
    expect = {"keep": first_signal, "reverse": OPPOSITE.get(first_signal), "none": "neutral"}
    if action not in ACTIONS:
        raise AIError(f"bad action: {action!r}")
    if v["signal"] != expect[action]:
        raise AIError(f"action {action} does not match signal {v['signal']}")
    v.pop("scenarios", None)
    return {**v, "action": action}


def parse_verdict(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        v = json.loads(text)
    except ValueError as e:
        raise AIError("reply is not JSON") from e
    if not isinstance(v, dict):
        raise AIError("reply is not an object")
    if v.get("signal") not in SIGNALS:
        raise AIError(f"bad signal: {v.get('signal')!r}")
    if not isinstance(v.get("confidence"), (int, float)) or isinstance(v["confidence"], bool) or not 0 <= v["confidence"] <= 1:
        raise AIError("bad confidence")
    if not isinstance(v.get("reasoning"), str) or not isinstance(v.get("cited_metrics"), dict):
        raise AIError("missing reasoning or cited_metrics")
    return {k: v[k] for k in ("signal", "confidence", "reasoning", "cited_metrics", "scenarios") if k in v}


ASSESSMENTS = {"good_call", "bad_call", "lucky", "unlucky", "inconclusive"}


def parse_postmortem(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        v = json.loads(text)
    except ValueError as e:
        raise AIError("reply is not JSON") from e
    if not isinstance(v, dict) or v.get("assessment") not in ASSESSMENTS:
        raise AIError("bad postmortem assessment")
    if not isinstance(v.get("what_happened"), str) or not v["what_happened"].strip():
        raise AIError("missing what_happened")
    adj = v.get("adjustments", [])
    if not isinstance(adj, list) or not all(isinstance(x, str) for x in adj):
        raise AIError("bad adjustments")
    for k in ("exit_review", "level_review"):
        if not isinstance(v.get(k), str) or not v[k].strip():
            raise AIError(f"missing {k}")
    lv = v.get("suggested_levels")
    if not isinstance(lv, dict) or not all(lv.get(k) is None or (isinstance(lv.get(k), (int, float)) and not isinstance(
            lv.get(k), bool) and 0 < lv[k] <= 50) for k in ("take_profit_pct", "stop_loss_pct")):
        raise AIError("bad suggested_levels")
    return {"assessment": v["assessment"], "what_happened": v["what_happened"].strip(), "adjustments": adj,
            "exit_review": v["exit_review"].strip(), "level_review": v["level_review"].strip(),
            "suggested_levels": {k: lv.get(k) for k in ("take_profit_pct", "stop_loss_pct")}}


class Analyzer:
    """V7: backend picked by ai.backend; both paths share prompt and parse_verdict."""

    def __init__(self, ai_cfg, keys, http=requests, calls=None):
        """calls: calllog.CallLog, or None to log nothing."""
        self.cfg, self.keys, self.http, self.calls = ai_cfg, keys, http, calls
        self.prompt_set = ai_cfg.get("prompt_set", "a")
        self.i = 0  # index of the last winning model
        self.stats = {}  # model -> {calls, ok, secs, tokens}

    def _free_models(self):
        """Free OpenRouter models, fetched once per Analyzer; ones that advertise response_format first, then by
        context length (small models last). Many working models don't advertise it, so it only ranks. Failure -> []."""
        if not hasattr(self, "_free"):
            try:
                r = self.http.get(OPENROUTER_MODELS_URL, timeout=30)
                r.raise_for_status()
                free = [m for m in r.json()["data"]
                        if all(float(m["pricing"].get(k) or 1) == 0 for k in ("prompt", "completion"))]
                free.sort(key=lambda m: ("response_format" not in (m.get("supported_parameters") or []),
                                         -(m.get("context_length") or 0)))
                self._free = [m["id"] for m in free]
            except (requests.RequestException, ValueError, KeyError, TypeError):
                log.warning("could not list free OpenRouter models, using configured ones only")
                self._free = []
        return self._free

    def _models(self):
        """Configured model first, then configured fallbacks, then every free model OpenRouter lists."""
        c = self.cfg
        ordered = [c["openrouter_model"], *c.get("openrouter_fallbacks", [])]
        if c.get("auto_free_models", True):
            ordered += self._free_models()
        return list(dict.fromkeys(ordered))

    def _call(self, prompt, model=None, trace=None):
        """Returns (text, total_tokens). trace, if given, receives the request body and raw reply for the call log."""
        backend, trace = self.cfg["backend"], {} if trace is None else trace
        system, split, user = prompt.partition(prompt_files.SPLIT)
        msgs = ([{"role": "system", "content": system}, {"role": "user", "content": user}] if split
                else [{"role": "user", "content": prompt}])
        if backend == "openrouter":
            url, timeout = OPENROUTER_URL, 60
            headers = {"Authorization": f"Bearer {self.keys['openrouter']}"}
            body = {"model": model or self.cfg["openrouter_model"], "messages": msgs, "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "reasoning": {"effort": "low"}}  # low: reasoning models burn 20k+ tokens otherwise
            extract = lambda d: (d["choices"][0]["message"]["content"], (d.get("usage") or {}).get("total_tokens", 0))
        elif backend == "ollama":
            url, timeout, headers = self.cfg["ollama_url"] + "/api/chat", 300, None
            body = {"model": self.cfg["ollama_model"], "messages": msgs, "stream": False, "format": "json",
                    "options": {"temperature": 0}}
            extract = lambda d: (d["message"]["content"], d.get("prompt_eval_count", 0) + d.get("eval_count", 0))
        else:
            raise AIError(f"unknown backend: {backend}")
        trace["request"] = body  # body only: the key lives in the headers and is never logged
        try:  # connection errors too: a down backend fails this pick, not the whole run
            r = self.http.post(url, **({"headers": headers} if headers else {}), json=body, timeout=timeout)
            r.raise_for_status()
            trace["response"] = r.json()
            text, tokens = extract(trace["response"])
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (401, 402, 403):
                raise AIAuthError(f"{backend} HTTP {code} (check API key/credits)") from e
            raise AIError(f"{backend} call failed: {type(e).__name__}" + (f" HTTP {code}" if code else "")) from e
        if not isinstance(text, str) or not text.strip():  # some reasoning models return content: null
            raise AIError(f"{backend} returned an empty reply")
        return text, tokens

    def _record(self, meta, trace, model, secs, result=None, error=None, check=None):
        if self.calls is None:
            return
        raw = trace.get("response") or {}
        usage = raw.get("usage") or {}
        valid = None
        if check and result is not None:
            try:
                check(result)
                valid = "valid"
            except ValidationError as e:
                valid = str(e)
        self.calls.write(**meta, prompt_set=self.prompt_set, backend=self.cfg["backend"], model=model, ok=int(error is None),
                         error=error, valid=valid, secs=round(secs, 2),
                         tokens_in=usage.get("prompt_tokens", usage.get("input_tokens", raw.get("prompt_eval_count"))),  # chat, decisions, ollama
                         tokens_out=usage.get("completion_tokens", usage.get("output_tokens", raw.get("eval_count"))), cost=usage.get("cost"),
                         request=trace.get("request"), response=trace.get("response"), result=result)

    def _roll(self, prompt, parse, label, meta=None, check=None):
        """OpenRouter: try up to max_model_tries models, rolling over on call failure, rate limit or unparsable
        reply, and sticking to the last winner so a dead model isn't retried on every pick. Result is tagged with
        the model that produced it. Ollama: single model. Per-model stats feed summary()."""
        backend = self.cfg["backend"]
        models = self._models() if backend == "openrouter" else [self.cfg.get("ollama_model", "ollama")]
        errors = []
        for n in range(min(self.cfg.get("max_model_tries", MAX_TRIES), len(models))):
            model = models[(self.i + n) % len(models)]
            st = self.stats.setdefault(model, {"calls": 0, "ok": 0, "secs": 0.0, "tokens": 0})
            st["calls"] += 1
            t0, trace = time.monotonic(), {}
            try:
                text, tokens = self._call(prompt, model, trace)
                result = parse(text)
            except AIAuthError as e:
                self._record(meta or {}, trace, model, time.monotonic() - t0, error=str(e))
                raise
            except AIError as e:
                self._record(meta or {}, trace, model, time.monotonic() - t0, error=str(e))
                st["secs"] += time.monotonic() - t0
                log.warning("%s: model %s failed (%s), trying next", label, model, e)
                errors.append(f"{model}: {e}")
                continue
            dt = time.monotonic() - t0
            st["ok"] += 1
            st["secs"] += dt
            st["tokens"] += tokens
            log.info("%s: model=%s ok %.1fs tokens=%s", label, model, dt, tokens)
            self.i = (self.i + n) % len(models)
            self._record(meta or {}, trace, model, dt, result=result, check=check)
            return {**result, "model": model} if backend == "openrouter" else result
        self.i = (self.i + 1) % len(models)  # all failed: start elsewhere next time
        raise AIError("all models failed: " + "; ".join(errors))

    def summary(self):
        """One line per model: calls/ok, total time, tokens. Empty if no queries were made."""
        return "\n".join(f"{m}: {s['ok']}/{s['calls']} ok, {s['secs']:.0f}s, {s['tokens']} tok"
                         for m, s in self.stats.items())

    def meta(self, process, ticker, templates, pick_id=None, context=None):
        return {"process": process, "ticker": ticker, "pick_id": pick_id, "context": context,
                "prompt_hash": prompt_files.version(self.prompt_set, *templates)}

    def analyze(self, pick):
        s = pick["snapshot"]
        meta = self.meta("analysis", pick["ticker"], ("analysis", "scenarios", "indicators", "why.json"), pick.setdefault("pick_id", calllog.new_id()),
                         {"close": s["technicals"].get("close"), "screener_signal": pick["signal"],
                          "trigger": pick.get("trigger"), "family": pick.get("family"), "snapshot": s, "news": pick.get("news"),
                          "study": {k: v for k, v in (pick.get("study") or {}).items() if k != "report"} or None, "trade": pick.get("trade"),
                          "asof": pick.get("asof")})  # asof: data date of a backfilled run (evaluate scores from it)
        return self._roll(build_prompt(pick, self.prompt_set), parse_verdict, pick["ticker"], meta,
                          lambda v: validate(v, s))

    def decide(self, pick, verdict, news=None):
        """Second call, decision models only (see decision.py). None when disabled or without an OpenRouter key."""
        if not self.cfg.get("decision_models", decision.MODELS) or not self.keys.get("openrouter"):
            return None
        s = pick["snapshot"]
        first = {k: verdict[k] for k in ("signal", "confidence", "reasoning", "rule_signal") if k in verdict}
        data = {k: rounded(s[k]) for k in ("fundamentals", "technicals")}
        news = news or decision.safe_news(pick["ticker"], self.http)
        args = (pick["ticker"], data, first, news, pick.setdefault("pick_id", calllog.new_id()),
                {"first_model": verdict.get("model"), "asof": pick.get("asof"), "trigger": pick.get("trigger"),
                 "family": pick.get("family")}, pick.get("trade"))
        d = self.judge(*args)
        return d if "error" in d else {**d, "hedge": self.judge(*args, hedge=True)}  # same call, opposite side only

    def target(self, technicals, signal, trade=None):
        """trade: per-pick overrides (watchlist) of take_profit_pct / stop_loss_* / decision_horizon_days."""
        return decision.target(technicals, signal, **decision.spec(self.cfg.get("trade") or self.cfg, trade),
                               account=self.cfg.get("account"))

    def judge(self, ticker, data, first, news, pick_id, context, trade=None, hedge=False):
        """One logged decision call on already prepared data (live alerts and replay.py share it). hedge: the same
        question for the opposite side (logged as process "hedge")."""
        models, key = self.cfg.get("decision_models", decision.MODELS), self.keys.get("openrouter")
        goal = self.target(data["technicals"], (trade or {}).get("signal") or first.get("signal"), trade)  # rule's side
        if hedge:
            goal = self.target(data["technicals"], "pre-bull" if goal["side"] == "short" else "pre-bear", trade)
        meta = self.meta("hedge" if hedge else "decision", ticker, decision.TEMPLATES, pick_id,
                         {**context, "close": data["technicals"].get("close"), "target": goal, "first_analysis": first,
                          "news": news})
        return decision.decide(models, key, ticker, data, first, news, goal, self.http, self.prompt_set,
                               lambda model, trace, secs, **kw: self._record(meta, trace, model, secs, **kw))

    def review(self, pick, verdict, dec):
        """Third call: the analysis model reviews its first call against the decision model. Never raises (V12):
        {"error": reason} means the first call stands."""
        s = pick["snapshot"]
        meta = self.meta("review", pick["ticker"], ("review", "indicators"), pick.setdefault("pick_id", calllog.new_id()),
                         {"close": s["technicals"].get("close"), "first": {k: verdict.get(k) for k in
                          ("signal", "confidence", "reasoning", "model")}, "decision": dec,
                          "screener_signal": pick.get("signal"), "family": pick.get("family"), "asof": pick.get("asof")})
        try:
            prompt = review_prompt(pick, verdict, dec, self.prompt_set)
            return validate(self._roll(prompt, lambda t: parse_final(t, verdict["signal"]), pick["ticker"], meta,
                                       lambda v: validate(v, s)), s)
        except (AIError, ValidationError, KeyError, TypeError) as e:
            log.warning("%s: review unavailable (%s)", pick["ticker"], e)
            return {"error": f"{type(e).__name__}: {e}"[:300]}

    def postmortem(self, prompt, label, context=None):
        """Same rollover, different reply schema (see parse_postmortem)."""
        return self._roll(prompt, parse_postmortem, label, self.meta("postmortem", label, ("postmortem", "indicators"), context=context))
