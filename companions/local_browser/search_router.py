"""Discovery only: upstream SearXNG provider, then one local-browser fallback.

No HTTP engine parsing, extraction, paid provider or additional aggregation here.
"""
from plugins.web._common import BaseWebSearchProvider

def get_provider(name):
    from agent.web_search_registry import get_provider as resolve
    return resolve(name)

class SearchPipelineProvider(BaseWebSearchProvider):
    NAME = "search-pipeline"
    DISPLAY_NAME = "SearXNG with local browser fallback"
    KEY_ENV = "SEARXNG_URL"

    def search(self, query: str, limit: int = 5) -> dict:
        primary = get_provider("searxng")
        try:
            result = primary.search(query, limit=limit)
        except Exception:
            result = {"success": False, "error": "SearXNG unavailable"}
        backend = "searxng"
        attempted = [backend]
        if not (result.get("success") and result.get("data", {}).get("web")):
            backend = "local-browser"
            attempted.append(backend)
            browser = get_provider(backend)
            try:
                result = browser.search(query, limit=limit)
            except Exception:
                result = {"success": False, "error": "Local browser unavailable"}
        return {**result, "data": {**result.get("data", {}), "search_backend": backend,
                                    "attempted_backends": attempted}}
