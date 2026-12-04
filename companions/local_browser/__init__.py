from .provider import LocalBrowserProvider


def register(ctx) -> None:
    from .search_router import SearchPipelineProvider
    ctx.register_web_search_provider(LocalBrowserProvider())
    ctx.register_web_search_provider(SearchPipelineProvider())
