import json
import os
import re
from dataclasses import dataclass

from django.utils import timezone


STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "in",
    "is",
    "it",
    "me",
    "month",
    "of",
    "on",
    "our",
    "the",
    "this",
    "to",
    "what",
    "which",
    "why",
    "with",
    "your",
}

PAYER_TERMS = {"payer", "cash", "collection", "collections", "claim", "claims", "denial", "denials", "credit", "ar", "outstanding", "realisation", "realization", "dso"}
DOCTOR_TERMS = {"doctor", "doctors", "consultant", "consultants", "utilisation", "utilization", "revenue", "payout", "session", "slot", "opd", "op"}
SPECIALTY_TERMS = {"specialty", "speciality", "cardiology", "dermatology", "oncology", "orthopaedics", "orthopedics"}
GLOBAL_TERMS = {"risk", "issue", "problem", "summary", "overall", "network", "platform"}


@dataclass
class KnowledgeDecision:
    answer: dict | None
    score: float
    rationale: dict


class LocalKnowledgeAgentService:
    POLICY_VERSION = "local_knowledge_agent_v1"
    QUERY_POLICY_VERSION = "local_query_router_v1"

    @classmethod
    def build_recommendation(cls, *, agent_name, prompt, context, fallback_text):
        recommendation = context.get("recommendation") or fallback_text or "Use the active recommendation pack."
        scope_label = context.get("scopeLabel") or context.get("situation") or "the current scope"
        impact_amount = float(context.get("impactAmount") or 0)
        confidence = float(context.get("confidence") or 0)
        learning = context.get("learning") or {}
        success_rate = float(learning.get("successRate") or 0)
        sample_size = int(learning.get("sampleSize") or 0)
        avg_cycle = float(learning.get("avgCycleHours") or 0)
        priority = cls._priority_band(impact_amount, confidence)

        sentences = [f"{recommendation} for {scope_label}."]
        if priority == "critical":
            sentences.append(f"Treat this as immediate because current value at risk is approximately INR {impact_amount:,.0f} with strong supporting evidence.")
        elif priority == "high":
            sentences.append(f"Prioritize this next because current value at risk is approximately INR {impact_amount:,.0f}.")
        else:
            sentences.append("Keep this in the next operating cycle and monitor the same evidence after execution.")
        if confidence:
            sentences.append(f"Evidence confidence is {round(confidence * 100, 1)}%.")
        if sample_size > 0:
            sentences.append(f"Local action memory shows {round(success_rate * 100, 1)}% completion effectiveness across {sample_size} similar actions.")
        if avg_cycle > 0:
            sentences.append(f"Average closure cycle for similar actions is {round(avg_cycle, 1)} hours.")
        if prompt:
            sentences.append("This recommendation is generated from local evidence, current KPI state, and historical action outcomes.")
        content = " ".join(sentences)
        metadata = {
            "engine": cls.POLICY_VERSION,
            "agentName": agent_name,
            "priority": priority,
            "usedAt": timezone.now().isoformat(),
            "evidenceKeys": sorted(list(context.keys())),
            "learningSampleSize": sample_size,
        }
        return content, metadata

    @classmethod
    def route_query(cls, question, answers):
        tokens = cls._tokens(question)
        answers = [item for item in answers if item]
        lowered_question = " ".join(sorted(tokens))
        # A generic question ("why is doctor utilisation down?") names no specific doctor/payer/
        # specialty -- it should route to the single global/overall candidate, not to whichever
        # per-entity candidate happens to share domain vocabulary (every doctor's evidence text
        # mentions "utilisation"). Only when the question actually names an entity do the
        # kind-specific boosts below get to compete for that entity's candidate.
        named_entity_matched = any(
            (answer.get("name") and str(answer["name"]).lower() in lowered_question)
            or (answer.get("owner") and str(answer["owner"]).lower() in lowered_question)
            for answer in answers
        )
        scored = []
        for answer in answers:
            score, rationale = cls._score_answer(tokens, answer, named_entity_matched)
            scored.append(KnowledgeDecision(answer=answer, score=score, rationale=rationale))
        if not scored:
            return None
        scored.sort(key=lambda item: (item.score, len((item.answer or {}).get("name", ""))), reverse=True)
        chosen = scored[0]
        payload = dict(chosen.answer)
        metadata = dict(payload.get("agentMetadata") or {})
        metadata.update({
            "engine": cls.QUERY_POLICY_VERSION,
            "usedAt": timezone.now().isoformat(),
            "question": question,
            "matchedScore": round(chosen.score, 3),
            "matchedTokens": chosen.rationale.get("matchedTokens", []),
            "kindBoost": chosen.rationale.get("kindBoost", 0),
            "candidateCount": len(scored),
        })
        payload["agentMode"] = "local_knowledge_agent"
        payload["agentMetadata"] = metadata
        return payload

    @classmethod
    def route_query_llm(cls, question, answers):
        """Same candidate match as route_query, then ask a local Ollama model to phrase the
        six narrative layers in response to the user's actual question. The LLM only ever sees
        the matched candidate's real computed facts (kpis/value/existing narrative) and is told
        not to invent numbers -- it rewrites prose, it doesn't compute anything. Any failure
        (Ollama down, timeout, bad JSON) falls back to the plain deterministic answer untouched."""
        base = cls.route_query(question, answers)
        if not base:
            return None
        if os.environ.get("ASK_EDNS_LLM_ENABLED", "true").lower() not in ("1", "true", "yes"):
            return base
        # Narration only reprases prose around the matched candidate's facts -- the same
        # (candidate, question-wording) pair always produces the same rewrite, so cache it
        # instead of paying a fresh Ollama round-trip every time (candidate library is rebuilt
        # hourly per _ask_candidates' cache TTL, so this rides along with it).
        from django.core.cache import cache as django_cache

        cache_key = "edns:ask:narration:" + "|".join(sorted(cls._tokens(question) | {str(base.get("kind")), str(base.get("id"))}))
        cached = django_cache.get(cache_key)
        if cached is not None:
            merged = dict(base)
            merged.update(cached)
            return merged
        narrated = cls._narrate_with_llm(question, base)
        if narrated is not base:
            django_cache.set(cache_key, {
                key: narrated[key]
                for key in ("observe", "compare", "explain", "impact", "predict", "recommend", "agentMode", "agentMetadata")
                if key in narrated
            }, timeout=3600)
        return narrated

    @classmethod
    def _narrate_with_llm(cls, question, answer):
        from .llm_client import get_ollama_client

        client = get_ollama_client()
        facts = {
            "name": answer.get("name"),
            "subtitle": answer.get("subtitle"),
            "kpis": answer.get("kpis"),
            "value": answer.get("value"),
            "owner": answer.get("owner"),
            "existingObserve": answer.get("observe"),
            "existingCompare": answer.get("compare"),
            "existingExplain": answer.get("explain"),
            "existingImpact": answer.get("impact"),
            "existingPredict": answer.get("predict"),
            "existingRecommend": answer.get("recommend"),
        }
        system = (
            "You are EDNS 360, a hospital operations analyst. Answer strictly using the JSON "
            "facts provided in the user message -- never invent numbers, names, or figures not "
            "present in those facts. Respond with ONLY a JSON object with exactly these six "
            "string keys: observe, compare, explain, impact, predict, recommend. Each value is "
            "1-2 concise sentences. You may use <b>...</b> around numbers for emphasis; no other "
            "HTML or markdown."
        )
        user = f"User question: {question}\n\nKnown real facts (JSON):\n{json.dumps(facts, default=str)}"
        raw = client.complete(system=system, user=user, max_tokens=500, temperature=0.2)
        if not raw:
            return answer
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return answer
        merged = dict(answer)
        for key in ("observe", "compare", "explain", "impact", "predict", "recommend"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                merged[key] = value.strip()
        metadata = dict(merged.get("agentMetadata") or {})
        metadata["narratedBy"] = "ollama"
        metadata["ollamaModel"] = client._model
        merged["agentMode"] = "ollama_llm"
        merged["agentMetadata"] = metadata
        return merged

    @classmethod
    def _score_answer(cls, question_tokens, answer, named_entity_matched):
        name = str(answer.get("name", ""))
        owner = str(answer.get("owner", ""))
        kind = str(answer.get("kind", "global"))
        evidence_text = " ".join(
            str(answer.get(field, ""))
            for field in ["name", "owner", "q", "observe", "compare", "explain", "impact", "predict", "recommend", "value", "subtitle"]
        )
        answer_tokens = cls._tokens(evidence_text)
        overlap = sorted(question_tokens & answer_tokens)
        score = float(len(overlap))
        lowered_question = " ".join(sorted(question_tokens))
        if name and name.lower() in lowered_question:
            score += 8.0
        if owner and owner.lower() in lowered_question:
            score += 3.0
        kind_boost = cls._kind_boost(question_tokens, kind, answer, named_entity_matched)
        score += kind_boost
        if question_tokens and answer_tokens:
            score += min(len(question_tokens & answer_tokens) / max(len(question_tokens), 1), 1.0)
        return score, {"matchedTokens": overlap, "kindBoost": kind_boost}

    @classmethod
    def _kind_boost(cls, question_tokens, kind, answer, named_entity_matched):
        boost = 0.0
        if not named_entity_matched:
            # No specific doctor/payer/specialty named in the question -- this is a global/
            # aggregate question ("why is doctor utilisation down?", "why is realisation low?").
            # Only the overall/global candidate should be favoured, regardless of which domain
            # nouns (doctor, utilisation, payer, realisation, ...) the question happens to use --
            # those same nouns appear in every per-entity candidate's evidence text too.
            if kind == "global" and question_tokens & (PAYER_TERMS | DOCTOR_TERMS | SPECIALTY_TERMS | GLOBAL_TERMS):
                boost += 6.0
            return boost
        if kind == "payer" and question_tokens & PAYER_TERMS:
            boost += 4.0
        if kind == "doctor" and question_tokens & DOCTOR_TERMS:
            boost += 4.0
        if kind == "specialty" and (question_tokens & SPECIALTY_TERMS or question_tokens & DOCTOR_TERMS):
            boost += 3.0
        if kind == "global" and question_tokens & GLOBAL_TERMS:
            boost += 2.0
        status_text = " ".join([
            str(answer.get("observe", "")),
            str(answer.get("recommend", "")),
            str(answer.get("impact", "")),
        ]).lower()
        if "cash" in status_text and question_tokens & PAYER_TERMS:
            boost += 1.5
        if "utilisation" in status_text and question_tokens & DOCTOR_TERMS:
            boost += 1.5
        return boost

    @staticmethod
    def _tokens(value):
        parts = re.findall(r"[a-z0-9]+", str(value or "").lower())
        return {part for part in parts if part and part not in STOPWORDS}

    @staticmethod
    def _priority_band(impact_amount, confidence):
        if impact_amount >= 2_000_000 or confidence >= 0.9:
            return "critical"
        if impact_amount >= 250_000 or confidence >= 0.75:
            return "high"
        return "standard"
