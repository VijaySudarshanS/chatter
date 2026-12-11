from .handlers import (
    delete_conversation,
    delete_knowledge_source,
    get_conversation,
    ingest_policy_pdf,
    ingest_product_csv,
    list_conversations,
    list_knowledge_sources,
    request_entity_too_large,
    search,
    send_message,
    upload_document,
)


def register_routes(app):
    from app import login_required

    routes = (
        ("GET", "/api/conversations", "list_conversations", list_conversations),
        (
            "GET",
            "/api/conversations/<int:conversation_id>",
            "get_conversation",
            get_conversation,
        ),
        (
            "DELETE",
            "/api/conversations/<int:conversation_id>",
            "delete_conversation",
            delete_conversation,
        ),
        (
            "GET",
            "/api/knowledge/sources",
            "list_knowledge_sources",
            list_knowledge_sources,
        ),
        (
            "DELETE",
            "/api/knowledge/sources/<source_type>/<int:source_id>",
            "delete_knowledge_source",
            delete_knowledge_source,
        ),
        ("POST", "/api/chat", "send_message", send_message),
        ("GET", "/api/search", "search", search),
        ("POST", "/api/documents", "upload_document", upload_document),
        ("POST", "/api/ingest/policies", "ingest_policy_pdf", ingest_policy_pdf),
        ("POST", "/api/ingest/products", "ingest_product_csv", ingest_product_csv),
    )
    for method, rule, endpoint, handler in routes:
        app.add_url_rule(
            rule,
            endpoint=endpoint,
            view_func=login_required(handler),
            methods=[method],
        )
    app.register_error_handler(413, request_entity_too_large)
