"""
API Documentation using OpenAPI/Swagger
"""

import copy
import os
import re
from typing import Any, cast

from flask import Blueprint, abort, current_app, jsonify, render_template_string
from flask_login import current_user

api_docs_bp = Blueprint("api_docs", __name__, url_prefix="/api-docs")


def _api_docs_public() -> bool:
    app_env = (os.environ.get("APP_ENV") or "production").strip().lower()
    debug = (os.environ.get("DEBUG") or "").strip().lower() in ("1", "true", "yes", "y")
    enable_swagger = (os.environ.get("ENABLE_SWAGGER_UI") or "false").strip().lower() in ("1", "true", "yes", "y")
    return debug or (app_env != "production" and enable_swagger)


@api_docs_bp.before_request
def _protect_api_docs_in_production():
    if _api_docs_public():
        return None
    if not current_user.is_authenticated:
        abort(404)
    # The full API map is internal: only administrative roles may read it in
    # production. Previously any logged-in tenant user could retrieve it.
    role = getattr(current_user, "role", None)
    if getattr(role, "slug", "") not in {"super_admin", "owner", "developer"}:
        abort(404)
    return None


OPENAPI_SPEC = {
    "openapi": "3.0.3",
    "info": {
        "title": "Azad ERP System API",
        "description": "RESTful API for managing retail, POS, inventory, sales, and accounting operations",
        "version": "2.0.0",
        "contact": {
            "name": "Azad Smart Systems",
            "email": "dev@example.com",
            "url": "https://azadsystems.com",
        },
        "license": {"name": "Proprietary", "url": "https://azadsystems.com/license"},
    },
    "servers": [
        {"url": "http://localhost:5000/api", "description": "Development server"},
        {"url": "https://api.yourdomain.com/api", "description": "Production server"},
    ],
    "tags": [
        {"name": "General", "description": "General system endpoints"},
        {"name": "Auth", "description": "Authentication endpoints"},
        {"name": "Customers", "description": "Customer management"},
        {"name": "Suppliers", "description": "Supplier management"},
        {"name": "Products", "description": "Product catalog"},
        {"name": "Warehouses", "description": "Warehouse management"},
        {"name": "Sales", "description": "Sales operations"},
        {"name": "Purchases", "description": "Purchase operations"},
        {"name": "Payments", "description": "Payment processing"},
        {"name": "Reports", "description": "Reporting and analytics"},
        {"name": "Search", "description": "Universal search"},
    ],
    "paths": {
        "/health": {
            "get": {
                "tags": ["General"],
                "summary": "Check API health",
                "security": [],
                "responses": {"200": {"description": "API is running"}},
            }
        },
        "/version": {
            "get": {
                "tags": ["General"],
                "summary": "Get API version",
                "security": [],
                "responses": {"200": {"description": "Version information"}},
            }
        },
        "/search": {
            "get": {
                "tags": ["Search"],
                "summary": "Universal search across entities",
                "description": "Search for customers, suppliers, or products",
                "parameters": [
                    {
                        "name": "type",
                        "in": "query",
                        "required": True,
                        "schema": {
                            "type": "string",
                            "enum": ["customers", "suppliers", "products"],
                        },
                        "description": "Type of entity to search",
                    },
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "Search query",
                    },
                ],
                "responses": {
                    "200": {
                        "description": "Search results",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "results": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "id": {"type": "integer"},
                                                    "text": {"type": "string"},
                                                },
                                            },
                                        }
                                    },
                                }
                            }
                        },
                    },
                    "401": {
                        "description": "Not authenticated",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            }
        },
        "/products": {
            "get": {
                "tags": ["Products"],
                "summary": "List products",
                "responses": {
                    "200": {"description": "List of products"},
                    "401": {
                        "description": "Not authenticated",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            }
        },
        "/products/{id}/info": {
            "get": {
                "tags": ["Products"],
                "summary": "Get product details",
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    }
                ],
                "responses": {
                    "200": {"description": "Product details"},
                    "401": {
                        "description": "Not authenticated",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "404": {"description": "Product not found or invalid ID"},
                },
            }
        },
        "/warehouses": {
            "get": {
                "tags": ["Warehouses"],
                "summary": "List accessible warehouses",
                "responses": {
                    "200": {"description": "List of warehouses"},
                    "401": {
                        "description": "Not authenticated",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            }
        },
    },
    "components": {
        "securitySchemes": {"sessionAuth": {"type": "apiKey", "in": "cookie", "name": "session"}},
        "schemas": {
            "Customer": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "name_ar": {"type": "string"},
                    "customer_type": {
                        "type": "string",
                        "enum": ["regular", "merchant", "partner"],
                    },
                    "phone": {"type": "string"},
                    "email": {"type": "string", "format": "email"},
                    "balance": {"type": "number"},
                    "is_active": {"type": "boolean"},
                },
            },
            "Product": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "name_ar": {"type": "string"},
                    "barcode": {"type": "string"},
                    "regular_price": {"type": "number"},
                    "merchant_price": {"type": "number"},
                    "partner_price": {"type": "number"},
                    "cost_price": {"type": "number"},
                    "quantity_in_stock": {"type": "integer"},
                    "is_active": {"type": "boolean"},
                },
            },
            "Error": {
                "type": "object",
                "properties": {
                    "error": {"type": "string"},
                    "message": {"type": "string"},
                },
            },
        },
    },
    "security": [{"sessionAuth": []}],
}


def _live_paths() -> dict[str, Any]:
    """Build path entries from the live URL map so the spec cannot go stale.

    The six hand-curated schemas in OPENAPI_SPEC are merged over this result,
    so rich request/response examples survive while every other endpoint is
    at least discoverable.
    """
    paths: dict[str, Any] = {}
    for rule in current_app.url_map.iter_rules():
        if rule.endpoint.startswith(("static", "api_docs")):
            continue
        # Keep the fuzzable surface bounded: the public /api/* namespace, not
        # every HTML page in the ERP.
        if not str(rule).startswith("/api/"):
            continue
        path = re.sub(r"<(?:int|string|float|uuid|path):([^>]+)>", r"{\1}", str(rule))
        entry = paths.setdefault(path, {})
        for method in sorted(m for m in (rule.methods or set()) if m not in {"HEAD", "OPTIONS"}):
            entry[method.lower()] = {
                "summary": rule.endpoint,
                "responses": {"200": {"description": "OK"}},
            }
    return paths


@api_docs_bp.route("/openapi.json")
def openapi_spec():
    """Return OpenAPI specification as JSON"""
    spec = cast("dict[str, Any]", copy.deepcopy(OPENAPI_SPEC))
    generated = _live_paths()
    generated.update(spec.get("paths", {}))
    spec["paths"] = generated
    spec["info"]["contact"]["name"] = current_app.config.get("DEVELOPER_NAME", spec["info"]["contact"].get("name"))
    spec["info"]["contact"]["email"] = current_app.config.get("DEVELOPER_EMAIL", spec["info"]["contact"].get("email"))
    spec["info"]["contact"]["url"] = current_app.config.get("DEVELOPER_WEBSITE", spec["info"]["contact"].get("url"))
    if not _api_docs_public():
        spec.pop("servers", None)
    return jsonify(spec)


@api_docs_bp.route("/")
def swagger_ui():
    """Swagger UI for API documentation"""
    html = """
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>API Documentation - Azad ERP System</title>
        <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui.css" integrity="sha384-wxLW6kwyHktdDGr6Pv1zgm/VGJh99lfUbzSn6HNHBENZlCN7W602k9VkGdxuFvPn" crossorigin="anonymous">
        <style>
            body { margin: 0; padding: 0; }
            .topbar { display: none; }
        </style>
    </head>
    <body>
        <div id="swagger-ui"></div>
        <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui-bundle.js" integrity="sha384-wmyclcVGX/WhUkdkATwhaK1X1JtiNrr2EoYJ+diV3vj4v6OC5yCeSu+yW13SYJep" crossorigin="anonymous"></script>
        <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui-standalone-preset.js" integrity="sha384-2YH8WDRaj7V2OqU/trsmzSagmk/E2SutiCsGkdgoQwC9pNUJV1u/141DHB6jgs8t" crossorigin="anonymous"></script>
        <script nonce="{{ csp_nonce() }}">
            window.onload = function() {
                SwaggerUIBundle({
                    url: '/api-docs/openapi.json',
                    dom_id: '#swagger-ui',
                    deepLinking: true,
                    presets: [
                        SwaggerUIBundle.presets.apis,
                        SwaggerUIStandalonePreset
                    ],
                    layout: "BaseLayout",
                    supportedSubmitMethods: ['get', 'post', 'put', 'delete', 'patch'],
                    defaultModelsExpandDepth: 1,
                    defaultModelExpandDepth: 1,
                    displayOperationId: false,
                    showExtensions: false,
                    showCommonExtensions: false,
                    tryItOutEnabled: true
                });
            };
        </script>
    </body>
    </html>
    """
    return render_template_string(html)


@api_docs_bp.route("/redoc")
def redoc():
    """ReDoc alternative documentation"""
    html = """
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>API Documentation - Azad ERP System</title>
        <style>
            body { margin: 0; padding: 0; }
        </style>
    </head>
    <body>
        <redoc spec-url='/api-docs/openapi.json'></redoc>
        <script type="module" src="https://cdn.jsdelivr.net/npm/redoc@latest/bundles/redoc.standalone.js"></script>
    </body>
    </html>
    """
    return render_template_string(html)
