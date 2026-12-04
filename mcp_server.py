"""Sakshi's checks as an MCP server: thin wrappers over service.py. Two transports:
  stdio (local agents):        python mcp_server.py
  streamable HTTP (the app):   mounted at /mcp by server.py, behind the same gate as /api/v1 (sign-in cookie or x-console-token)."""
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

import service

mcp = MCPServer("sakshi", instructions=(
    "Sakshi checks what is said in a bank sale against the product's approved fact sheet. Answer only from what the tools "
    "return and name the page. The tools are advisory: they never approve or refuse a sale."))


@mcp.tool()
async def check_claim(text: str, product: str = "securegrow-plan", lang: str = "") -> dict:
    """Check what a seller or customer said against the product's fact sheet. Returns each claim's verdict (ok,
    contradiction, unverifiable) with the fact and page, the private note for the seller, what to tell the customer if the
    seller does not correct it, the terms disclosed in this turn and the required terms still missing."""
    result = await service.check(text=text, product=product, lang=lang)
    return {k: v for k, v in result.items() if k != "tokens"}


@mcp.tool()
def required_disclosures(product: str = "securegrow-plan") -> list:
    """The terms a seller must state before a sale, each with the plain statement and the page of the product document."""
    return service.required_disclosures(product)


@mcp.tool()
def explain_term(term: str, product: str = "securegrow-plan") -> dict:
    """One term of the product (returns, lock_in, withdrawal, charges, bundling) as the fact sheet states it, with its page."""
    try:
        return service.explain_term(product, term)
    except KeyError:
        return {"error": f"No fact for '{term}'. Terms: returns, lock_in, withdrawal, charges, bundling."}


@mcp.tool()
def get_fact(topic: str) -> dict:
    """The official term of the default product, the same lookup Sakshi's voice uses when a customer asks. topic: returns,
    lock_in, withdrawal, charges or bundling."""
    try:
        term = service.explain_term(None, topic)
    except KeyError:
        return {"status": "error", "message": "No such term. Say you cannot verify it, and ask the seller to show it in the product document."}
    return {"status": "ok", "message": term["say"], "section": term["label"], "page": term["page"]}


def http_app():
    """The streamable-HTTP app, to be mounted at /mcp. The caller has already passed the gate, so the Host-header check
    that protects an unauthenticated localhost server is off (it would refuse the Cloud Run host name)."""
    return mcp.streamable_http_app(streamable_http_path="/", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


if __name__ == "__main__":
    mcp.run("stdio")
