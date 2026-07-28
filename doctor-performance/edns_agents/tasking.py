from django.utils import timezone


class AgentTaskingService:
    @classmethod
    def assignment_contract(cls, *, agent=None, situation=None, recommendation=None, action=None, question=None):
        domain = cls._domain(recommendation, situation)
        action_template = {}
        if recommendation and recommendation.recommendation_definition:
            action_template = recommendation.recommendation_definition.action_template or {}
        objective = action_template.get("objective") or cls._default_objective(domain, recommendation, situation)
        steps = action_template.get("steps") or cls._default_steps(domain, recommendation, situation)
        evidence_required = action_template.get("evidenceRequired") or cls._default_evidence(domain)
        acceptance = action_template.get("acceptanceCriteria") or cls._default_acceptance(domain)
        output_schema = action_template.get("outputSchema") or cls._default_output_schema(domain)
        guardrails = action_template.get("guardrails") or cls._default_guardrails(domain)
        escalation = action_template.get("escalation") or cls._default_escalation(action)
        scope_label = situation.scope_label if situation else "current scope"
        owner_role = action.owner_role if action else (recommendation.recommendation_definition.owner_role if recommendation and recommendation.recommendation_definition else "Operations head")

        prompt_text = cls._render_prompt(
            agent_name=agent.name if agent else "EDNS Agent",
            owner_role=owner_role,
            scope_label=scope_label,
            objective=objective,
            steps=steps,
            evidence_required=evidence_required,
            acceptance=acceptance,
            guardrails=guardrails,
            question=question,
        )

        return {
            "agentCode": agent.code if agent else "",
            "agentName": agent.name if agent else "EDNS Agent",
            "agentType": agent.agent_type if agent else "local_task_agent",
            "mode": "local_knowledge_agent",
            "domain": domain,
            "ownerRole": owner_role,
            "scopeType": situation.scope_type if situation else "global",
            "scopeKey": situation.scope_key if situation else "",
            "scopeLabel": scope_label,
            "objective": objective,
            "steps": steps,
            "evidenceRequired": evidence_required,
            "acceptanceCriteria": acceptance,
            "outputSchema": output_schema,
            "guardrails": guardrails,
            "escalation": escalation,
            "taskPrompt": prompt_text,
            "question": question or "",
            "generatedAt": timezone.now().isoformat(),
        }

    @staticmethod
    def _domain(recommendation, situation):
        if recommendation and recommendation.recommendation_definition:
            return recommendation.recommendation_definition.domain or "operations"
        if situation and situation.situation_definition:
            return situation.situation_definition.domain or "operations"
        return "operations"

    @staticmethod
    def _default_objective(domain, recommendation, situation):
        if recommendation:
            return f"Execute '{recommendation.title}' using current evidence and close the linked operational gap."
        if domain == "doctor-utilisation":
            return "Restore utilisation by correcting demand-capacity mismatch and session execution variance."
        if domain == "credit-realisation":
            return "Recover cash conversion by resolving approval-to-payment leakage and overdue exposure."
        return f"Resolve the current issue for {situation.scope_label if situation else 'the current scope'} using governed evidence."

    @staticmethod
    def _default_steps(domain, recommendation, situation):
        scope_label = situation.scope_label if situation else "the current scope"
        if domain == "doctor-utilisation":
            return [
                f"Validate the affected scope and confirm that {scope_label} is below target on utilisation or throughput.",
                "Review supporting sessions, no-show patterns, start-delay evidence, and current slot mix.",
                "Select the smallest feasible roster or capacity adjustment that addresses the verified bottleneck.",
                "Create the corrective owner action and define the review window for post-change KPI movement.",
            ]
        if domain == "credit-realisation":
            return [
                f"Confirm the outstanding, denial, or slow-collection exposure for {scope_label} from current claims evidence.",
                "Separate the issue into approval, payment, allocation, and overdue buckets before acting.",
                "Choose the highest-recovery next step such as escalation, follow-up, correction, or remittance allocation.",
                "Record expected recovery and the evidence that will prove the collection task is complete.",
            ]
        return [
            "Validate the issue against current KPI, signal, and RCA evidence.",
            "Choose the smallest verified corrective action that fits the recorded owner role.",
            "Document what will change, when it will be reviewed, and what evidence will confirm closure.",
        ]

    @staticmethod
    def _default_evidence(domain):
        common = [
            "Current KPI result and status",
            "Linked signal or situation evidence",
            "Relevant RCA finding",
            "Expected recovery amount or operational benefit",
        ]
        if domain == "doctor-utilisation":
            return common + [
                "Doctor session or slot evidence",
                "Attendance, no-show, or start-delay evidence",
            ]
        if domain == "credit-realisation":
            return common + [
                "Claim, payment, and outstanding evidence",
                "Denial, short-pay, or remittance allocation evidence",
            ]
        return common

    @staticmethod
    def _default_acceptance(domain):
        if domain == "doctor-utilisation":
            return [
                "Assigned corrective action has a named operational owner.",
                "The selected intervention is traceable to verified utilisation evidence.",
                "A review date exists for utilisation movement after execution.",
            ]
        if domain == "credit-realisation":
            return [
                "Assigned corrective action has a named revenue-cycle owner.",
                "Expected recovery amount is recorded before execution.",
                "Closure evidence proves recovery, allocation, or escalation outcome.",
            ]
        return [
            "Task is assigned to a valid owner role.",
            "Execution is supported by current evidence.",
            "Closure evidence is defined before completion.",
        ]

    @staticmethod
    def _default_output_schema(domain):
        base = {
            "summary": "string",
            "nextAction": "string",
            "expectedImpact": "number",
            "evidenceUsed": ["string"],
            "closureEvidenceRequired": ["string"],
        }
        if domain == "credit-realisation":
            base["recoveryAmount"] = "number"
        if domain == "doctor-utilisation":
            base["capacityChange"] = "string"
        return base

    @staticmethod
    def _default_guardrails(domain):
        rules = [
            "Use only local EDNS evidence and persisted metadata.",
            "Do not invent missing facts or external dependencies.",
            "Keep the recommendation aligned to the assigned owner role and available evidence.",
        ]
        if domain == "credit-realisation":
            rules.append("Do not claim recovery unless the relevant payment, allocation, or escalation evidence is recorded.")
        if domain == "doctor-utilisation":
            rules.append("Do not recommend capacity changes without linked demand or utilisation evidence.")
        return rules

    @staticmethod
    def _default_escalation(action):
        return {
            "condition": "Escalate when owner action is blocked, overdue, or unsupported by required evidence.",
            "targetRole": action.owner_role if action else "Operations head",
        }

    @staticmethod
    def _render_prompt(*, agent_name, owner_role, scope_label, objective, steps, evidence_required, acceptance, guardrails, question=None):
        lines = [
            f"Agent: {agent_name}",
            f"Owner role: {owner_role}",
            f"Scope: {scope_label}",
            f"Objective: {objective}",
            "Execution steps:",
        ]
        lines.extend([f"- {step}" for step in steps])
        lines.append("Required evidence:")
        lines.extend([f"- {item}" for item in evidence_required])
        lines.append("Acceptance criteria:")
        lines.extend([f"- {item}" for item in acceptance])
        lines.append("Guardrails:")
        lines.extend([f"- {item}" for item in guardrails])
        if question:
            lines.append(f"Question: {question}")
        lines.append("Output requirement: produce a grounded summary, next action, expected impact, and required closure evidence.")
        return "\n".join(lines)
