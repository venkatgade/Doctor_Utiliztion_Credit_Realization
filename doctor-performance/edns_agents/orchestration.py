from dataclasses import dataclass

from edns_agents.knowledge import LocalKnowledgeAgentService


@dataclass
class AgentResponse:
    mode: str
    content: str
    metadata: dict


class AgentOrchestratorService:
    @staticmethod
    def run(*, agent_name, prompt, context, fallback_builder):
        fallback_text = fallback_builder() if fallback_builder else "Use the active recommendation pack."
        content, metadata = LocalKnowledgeAgentService.build_recommendation(
            agent_name=agent_name,
            prompt=prompt,
            context=context or {},
            fallback_text=fallback_text,
        )
        return AgentResponse(mode="local_knowledge_agent", content=content, metadata=metadata)
