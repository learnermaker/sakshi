"""Sakshi's checks as an A2A agent: a small ADK agent whose tools are service.py. Mounted at /a2a by server.py."""
from google.adk.agents import LlmAgent

import listener
import service


async def check_claim(text: str, product: str = "securegrow-plan", lang: str = "") -> dict:
    """Check what a seller or customer said against the product's fact sheet. Returns each claim's verdict
    (ok, contradiction or unverifiable) with the fact and page, what to tell the seller privately, and what to tell
    the customer if the seller does not correct it."""
    result = await service.check(text=text, product=product, lang=lang)
    return {k: v for k, v in result.items() if k != "tokens"}


def required_disclosures(product: str = "securegrow-plan") -> list:
    """The terms a seller must state before a sale, each with the plain statement and the page of the product document."""
    return service.required_disclosures(product)


def explain_term(term: str, product: str = "securegrow-plan") -> dict:
    """One term of the product (returns, lock_in, withdrawal, charges, bundling) as the fact sheet states it, with its page."""
    try:
        return service.explain_term(product, term)
    except KeyError:
        return {"error": f"No fact for '{term}'. Terms: returns, lock_in, withdrawal, charges, bundling."}


INSTRUCTION = ("You are Sakshi's checking service for bank sales. Use check_claim for anything a seller or customer said, "
               "required_disclosures for the terms that must be stated, and explain_term for one term. Answer only from "
               "what the tools return, briefly, naming the page. You never approve or refuse a sale; a person decides.")


def build(model=None):
    return LlmAgent(name="sakshi_checks", model=model or listener.MODEL, description=(
        "Checks sales-desk statements about a bank product against its approved fact sheet and lists the terms that must be "
        "disclosed. Advisory only: it never decides a sale."), instruction=INSTRUCTION,
        tools=[check_claim, required_disclosures, explain_term])


def card(public_url):
    """The Agent Card, written out: three skills with a description, tags and an example each. No secret in it."""
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, APIKeySecurityScheme, SecurityRequirement, SecurityScheme, StringList

    key = SecurityScheme(api_key_security_scheme=APIKeySecurityScheme(
        location="header", name="x-console-token", description="Sakshi console token, given by the bank's Sakshi administrator"))
    skills = [
        AgentSkill(id="check_claim", name="Check a claim", tags=["compliance", "bank", "fact-check"],
                   description="Check what a seller or customer said against the product's approved fact sheet. Returns each claim's "
                               "verdict with the fact and page, the private note for the seller, and what to tell the customer.",
                   examples=["The seller said: this plan gives 12 percent returns, fully guaranteed."]),
        AgentSkill(id="required_disclosures", name="Required disclosures", tags=["compliance", "bank", "disclosure"],
                   description="List the terms a seller must state before a sale, each with the plain statement and its page.",
                   examples=["Which terms must be disclosed for securegrow-plan?"]),
        AgentSkill(id="explain_term", name="Explain a term", tags=["compliance", "bank", "product-terms"],
                   description="One term of the product (returns, lock_in, withdrawal, charges, bundling) as the fact sheet states it.",
                   examples=["What is the lock-in of securegrow-plan?"]),
    ]
    for skill in skills:
        skill.security_requirements.append(SecurityRequirement(schemes={"console_token": StringList()}))
    return AgentCard(
        name="Sakshi checks", description="Checks sales-desk statements about a bank product against its approved fact sheet and "
        "lists the terms that must be disclosed. Advisory only: a person decides a sale.", version="0.1.0",
        supported_interfaces=[AgentInterface(url=public_url.rstrip("/") + "/a2a", protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=True), security_schemes={"console_token": key},
        default_input_modes=["text/plain"], default_output_modes=["text/plain"], skills=skills)


def a2a_app(public_url="http://localhost:8765"):
    """The ADK agent as a Starlette A2A app. Its routes (and the Agent Card) are added at startup, so its lifespan must run:
    server.py runs it inside its own. The card declares the x-console-token API key and holds no secret."""
    from urllib.parse import urlsplit

    from google.adk.a2a.utils.agent_to_a2a import to_a2a

    parts = urlsplit(public_url)
    return to_a2a(build(), host=parts.hostname, port=parts.port or (443 if parts.scheme == "https" else 80),
                  protocol=parts.scheme, rpc_path="/a2a", agent_card=card(public_url))
