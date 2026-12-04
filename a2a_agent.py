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


def a2a_app(public_url="http://localhost:8765"):
    """The ADK agent as a Starlette A2A app. Its routes (and the Agent Card) are added at startup, so its lifespan must run:
    server.py runs it inside its own. The card declares the x-console-token API key and holds no secret."""
    from urllib.parse import urlsplit

    from a2a.types import APIKeySecurityScheme, SecurityScheme
    from google.adk.a2a.utils.agent_to_a2a import to_a2a

    parts = urlsplit(public_url)
    scheme = SecurityScheme(api_key_security_scheme=APIKeySecurityScheme(
        location="header", name="x-console-token", description="Sakshi console token, given by the bank's Sakshi administrator"))
    return to_a2a(build(), host=parts.hostname, port=parts.port or (443 if parts.scheme == "https" else 80),
                  protocol=parts.scheme, rpc_path="/a2a", security_schemes={"console_token": scheme},
                  default_skill_security=[{"console_token": []}])
