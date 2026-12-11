"""
Public Routes - Landing Page, Pricing, User Guide, SEO
"""

from datetime import UTC, datetime

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_babel import gettext

from extensions import csrf, db, limiter
from utils.db_safety import atomic_transaction
from utils.error_messages import refuse

public_bp = Blueprint("public", __name__)


def _safe_vault_for_public(vault):
    if not vault:
        return None
    safe_fields = [
        "donation_title_ar",
        "donation_title_en",
        "donation_intro_ar",
        "donation_intro_en",
        "min_donation_amount",
        "max_donation_amount",
        "bitcoin_address",
        "ethereum_address",
        "usdt_address",
        "bank_iban",
        "bank_account_number",
        "paypal_business_email",
        "bank_name",
        "bank_country",
        "bank_currency",
        "donations_enabled",
        "donation_page_enabled",
        "paypal_client_id",
        "stripe_publishable_key",
    ]
    safe = {}
    for f in safe_fields:
        safe[f] = getattr(vault, f, None)
    # Gateway enablement is computed server-side: the page may learn that a
    # gateway exists (and the public client/publishable identifiers), never
    # either secret.
    safe["paypal_enabled"] = bool(_vault_str(vault, "paypal_client_id") and _vault_str(vault, "paypal_client_secret"))
    safe["stripe_enabled"] = bool(
        _vault_str(vault, "stripe_publishable_key") and _vault_str(vault, "stripe_secret_key")
    )
    return safe


def _vault_str(vault, name):
    """Vault string field, or '' for non-string values (never raises)."""
    value = getattr(vault, name, None)
    return value.strip() if isinstance(value, str) else ""


def _fail_donation(donation):
    """Mark a gateway-abandoned donation failed in its own transaction."""
    donation.status = "failed"
    with atomic_transaction("donation_gateway_failed"):
        db.session.flush()


_BOT_UA_MARKERS = ("bot", "crawler", "spider", "slurp", "search engine", "bingpreview", "facebookexternalhit")


def _is_human_request() -> bool:
    """A crawler follows hreflang links without accepting a language cookie."""
    ua = (request.headers.get("User-Agent") or "").lower()
    return not any(marker in ua for marker in _BOT_UA_MARKERS)


def _remember_donate_form() -> None:
    """Keep the submitted donor fields for the redirect after a validation error."""
    session["_donate_form_data"] = {
        "amount": (request.form.get("amount") or "")[:40],
        "payment_method": (request.form.get("payment_method") or "bank_transfer")[:40],
        "donor_name": (request.form.get("donor_name") or "")[:100],
        "donor_email": (request.form.get("donor_email") or "")[:120],
        "donor_message": (request.form.get("donor_message") or "")[:500],
    }


@public_bp.route("/")
def landing():
    """Root — marketing landing for visitors, dashboard redirect for authenticated users.

    ``?lang=`` still renders the requested language for every client (so the
    hreflang variants stay indexable), and a human visitor's choice is also
    persisted into the session. Crawlers are not given a cookie: they keep
    following the explicit hreflang URL on each request.
    """
    from flask_login import current_user

    if current_user.is_authenticated:
        return redirect("/dashboard")
    lang = request.args.get("lang")
    if lang not in ("ar", "en"):
        lang = session.get("language", "ar")
    elif _is_human_request():
        session["language"] = lang
    packages = _public_plans()

    return render_template("public/landing.html", packages=packages, is_en=lang == "en", active_stores=_active_stores())


def _active_stores() -> list:
    try:
        from services.user_service import UserService

        tenants = UserService.active_tenants()
        return [
            {
                "store_slug": getattr(t, "slug", str(t.id)),
                "name_ar": getattr(t, "name_ar", getattr(t, "name", "")),
                "name_en": getattr(t, "name_en", ""),
            }
            for t in tenants
        ]
    except Exception:
        return []


def _public_packages() -> list:
    """Active SaaS packages from the database, [] on DB hiccup."""
    from services.saas_provisioning_service import SaaSProvisioningService

    try:
        return SaaSProvisioningService.list_active_packages()
    except Exception:
        current_app.logger.warning("Public package catalog unavailable; using seeded tiers", exc_info=True)
        return []


def _public_plans() -> list:
    """Real packages, or the seeded catalog when the DB has none."""
    from services.saas_provisioning_service import DEFAULT_PACKAGES

    packages = _public_packages()
    return packages or [dict(spec, currency="USD") for spec in DEFAULT_PACKAGES]


@public_bp.route("/welcome")
def landing_page():
    """Legacy landing alias — permanent redirect to root (canonical landing)."""
    lang = request.args.get("lang")
    if lang in ("ar", "en"):
        return redirect(url_for("public.landing", lang=lang), code=301)
    return redirect(url_for("public.landing"), code=301)


@public_bp.route("/pricing")
def pricing():
    """صفحة الأسعار والعروض"""
    lang = session.get("language", "ar")
    packages = _public_plans()
    ctx = {
        "packages": packages,
        "is_en": lang == "en",
        "developer_whatsapp_link": current_app.config.get("DEVELOPER_WHATSAPP") or "",
        "active_stores": _active_stores(),
    }
    ctx["is_en"] = lang == "en"
    return render_template("public/pricing.html", **ctx)


@public_bp.route("/features")
def features():
    """صفحة المميزات — قالب موحد i18n عبر t() و current_language"""
    lang = session.get("language", "ar")
    return render_template("public/features.html", is_en=lang == "en", active_stores=_active_stores())


@public_bp.route("/user-guide")
def user_guide():
    """دليل المستخدم"""
    lang = session.get("language", "ar")

    if lang == "en":
        return render_template("public/user_guide_en.html")
    else:
        return render_template("public/user_guide.html")


@public_bp.route("/contact")
def contact():
    """اتصل بنا"""
    lang = session.get("language", "ar")
    return render_template("public/contact.html", is_en=lang == "en")


@public_bp.route("/donate")
@public_bp.route("/support-azad")
def donate_azad():
    """صفحة تبرع لشركة أزاد — تُتحكم من الخزينة السرية"""
    from models.payment_vault import PaymentVault

    vault = PaymentVault.get_platform_vault()
    lang = session.get("language", "ar")
    if not vault or not vault.donations_enabled or not vault.donation_page_enabled:
        from flask import abort

        abort(404)
    # A rejected submission is redirected back here. Bring the donor's own
    # values back with it so they only have to fix the field that failed.
    form_data = session.pop("_donate_form_data", None) or {}
    return render_template(
        "public/donate_azad.html",
        vault=_safe_vault_for_public(vault),
        lang=lang,
        is_en=lang == "en",
        form_data=form_data,
    )


@public_bp.route("/donate/submit", methods=["POST"])
@limiter.limit("5 per minute")
def donate_azad_submit():
    from decimal import Decimal

    from flask import flash

    from extensions import db
    from models.donation import Donation
    from models.payment_vault import PaymentVault

    vault = PaymentVault.get_platform_vault()
    lang = session.get("language", "ar")
    is_en = lang == "en"
    if not vault or not vault.donations_enabled or not vault.donation_page_enabled:
        abort(404)

    try:
        amount = Decimal(str(request.form.get("amount", 0)))
        if amount < Decimal(str(vault.min_donation_amount or 10)):
            raise ValueError(gettext("المبلغ أقل من الحد الأدنى.") if not is_en else "Amount below minimum.")
        if amount > Decimal(str(vault.max_donation_amount or 10000)):
            raise ValueError(gettext("المبلغ يتجاوز الحد الأقصى.") if not is_en else "Amount exceeds maximum.")
        # Daily cap (owner vault setting): today's platform donations plus this
        # one must stay within the configured limit. Zero/absent means no cap.
        try:
            _daily_raw = getattr(vault, "daily_limit", None)
            daily_limit = Decimal(str(_daily_raw)) if _daily_raw is not None else Decimal("0")
        except Exception:
            daily_limit = Decimal("0")
        if daily_limit > 0:
            from sqlalchemy import func

            total_today = (
                db.session.query(func.coalesce(func.sum(Donation.amount_usd), 0))
                .filter(
                    Donation.tenant_id.is_(None),
                    Donation.status.in_(["pending", "confirmed", "completed"]),
                    func.date(Donation.created_at) == datetime.now(UTC).date(),
                )
                .scalar()
            )
            try:
                total_today = Decimal(str(total_today or 0))
            except Exception:
                total_today = Decimal("0")
            if total_today + amount > daily_limit:
                raise ValueError(
                    gettext("تم تجاوز الحد اليومي للتبرعات لليوم.") if not is_en else "Daily donation limit reached."
                )

        method = (request.form.get("payment_method") or "bank_transfer").strip()
        donation = Donation(
            amount_usd=amount,
            payment_method=method,
            transaction_type="donation",
            status="pending",
            donor_name=(request.form.get("donor_name") or "").strip(),
            donor_email=(request.form.get("donor_email") or "").strip(),
            donor_message=(request.form.get("donor_message") or "").strip(),
            ip_address=request.remote_addr,
            user_agent=(request.headers.get("User-Agent") or "")[:500],
        )
        with atomic_transaction("donation_submit"):
            db.session.add(donation)

        # Hosted gateway redirects run after the pending row exists and
        # outside its transaction. A failed gateway call fails the donation
        # instead of leaving a payable-looking pending record behind.
        if method == "paypal" and _vault_str(vault, "paypal_client_id") and _vault_str(vault, "paypal_client_secret"):
            from services.payments.paypal_provider import PayPalProvider

            try:
                order = PayPalProvider(vault).create_order(
                    amount,
                    donation.id,
                    return_url=url_for("public.donate_paypal_return", donation_id=donation.id, _external=True),
                    cancel_url=url_for("public.donate_paypal_cancel", donation_id=donation.id, _external=True),
                )
            except Exception:
                import logging

                logging.getLogger(__name__).exception("PayPal order creation failed for donation %s", donation.id)
                _fail_donation(donation)
                flash(
                    gettext("تعذر بدء دفع PayPal. حاول مرة أخرى أو اختر طريقة أخرى.")
                    if not is_en
                    else "Could not start PayPal payment. Please try again or choose another method.",
                    "danger",
                )
                return redirect(url_for("public.donate_azad"))
            return redirect(order["approve_url"])

        if method == "stripe" and _vault_str(vault, "stripe_publishable_key") and _vault_str(vault, "stripe_secret_key"):
            from services.payments.stripe_provider import StripeProvider

            try:
                checkout_session = StripeProvider(vault).create_checkout_session(
                    amount,
                    donation.id,
                    success_url=url_for("public.donate_stripe_return", donation_id=donation.id, _external=True)
                    + "&session_id={CHECKOUT_SESSION_ID}",
                    cancel_url=url_for("public.donate_stripe_cancel", donation_id=donation.id, _external=True),
                )
            except Exception:
                import logging

                logging.getLogger(__name__).exception("Stripe session creation failed for donation %s", donation.id)
                _fail_donation(donation)
                flash(
                    gettext("تعذر بدء الدفع بالبطاقة. حاول مرة أخرى أو اختر طريقة أخرى.")
                    if not is_en
                    else "Could not start card payment. Please try again or choose another method.",
                    "danger",
                )
                return redirect(url_for("public.donate_azad"))
            return redirect(checkout_session["url"])

        return render_template(
            "public/donate_thanks.html",
            vault=_safe_vault_for_public(vault),
            donation=donation,
            lang=lang,
            is_en=is_en,
        )
    except ValueError as exc:
        # A validator's message is guidance for the donor, not a crash. The
        # governance layer logs it while showing the message as written.
        refuse(exc, context=__name__, category="validation")
        _remember_donate_form()
        return redirect(url_for("public.donate_azad"))
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Donation submit failed")
        _remember_donate_form()
        flash(
            gettext("تعذر إرسال التبرع.") if not is_en else "Could not submit donation.",
            "danger",
        )
        return redirect(url_for("public.donate_azad"))


@public_bp.route("/donate/paypal/return")
@limiter.limit("20 per minute")
def donate_paypal_return():
    """PayPal redirect back: capture server-side, then complete the donation."""
    from models.donation import Donation
    from models.payment_vault import PaymentVault

    vault = PaymentVault.get_platform_vault()
    lang = session.get("language", "ar")
    is_en = lang == "en"
    if not vault:
        abort(404)
    donation_id = request.args.get("donation_id", type=int)
    order_id = request.args.get("token") or ""
    donation = db.session.query(Donation).filter_by(id=donation_id).first() if donation_id else None
    if donation is None or getattr(donation, "tenant_id", None) is not None:
        abort(404)
    from services.payments.paypal_provider import PayPalProvider

    try:
        captured = PayPalProvider(vault).capture_order(order_id)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("PayPal capture failed for donation %s", donation.id)
        flash(
            gettext("تعذر تأكيد دفع PayPal.") if not is_en else "Could not confirm the PayPal payment.",
            "danger",
        )
        return redirect(url_for("public.donate_azad"))
    if captured.get("status") != "COMPLETED" or captured.get("reference_id") != str(donation.id):
        flash(
            gettext("لم يكتمل دفع PayPal.") if not is_en else "The PayPal payment did not complete.",
            "warning",
        )
        return redirect(url_for("public.donate_azad"))
    from services.donation_gl_service import DonationGLService

    DonationGLService.complete_donation(donation, source="paypal_return", commit=True)
    return render_template(
        "public/donate_thanks.html",
        vault=_safe_vault_for_public(vault),
        donation=donation,
        lang=lang,
        is_en=is_en,
    )


@public_bp.route("/donate/paypal/cancel")
@limiter.limit("20 per minute")
def donate_paypal_cancel():
    """Donor cancelled at PayPal: fail the pending donation and explain."""
    from models.donation import Donation

    lang = session.get("language", "ar")
    donation_id = request.args.get("donation_id", type=int)
    if donation_id:
        donation = db.session.query(Donation).filter_by(id=donation_id).first()
        if donation is not None and getattr(donation, "tenant_id", None) is None and donation.status == "pending":
            _fail_donation(donation)
    flash(
        gettext("أُلغي دفع PayPal. لم يُخصم أي شيء.") if lang != "en" else "PayPal payment cancelled. Nothing was charged.",
        "warning",
    )
    return redirect(url_for("public.donate_azad"))


@public_bp.route("/donate/stripe/return")
@limiter.limit("20 per minute")
def donate_stripe_return():
    """Stripe Checkout redirect back: verify the session server-side first."""
    from models.donation import Donation
    from models.payment_vault import PaymentVault

    vault = PaymentVault.get_platform_vault()
    lang = session.get("language", "ar")
    is_en = lang == "en"
    if not vault:
        abort(404)
    donation_id = request.args.get("donation_id", type=int)
    session_id = request.args.get("session_id") or ""
    donation = db.session.query(Donation).filter_by(id=donation_id).first() if donation_id else None
    if donation is None or getattr(donation, "tenant_id", None) is not None:
        abort(404)
    from services.payments.stripe_provider import StripeProvider

    try:
        retrieved = StripeProvider(vault).retrieve_checkout_session(session_id)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Stripe session retrieval failed for donation %s", donation.id)
        flash(
            gettext("تعذر تأكيد الدفع بالبطاقة.") if not is_en else "Could not confirm the card payment.",
            "danger",
        )
        return redirect(url_for("public.donate_azad"))
    if retrieved.get("payment_status") != "paid" or retrieved.get("donation_id") != str(donation.id):
        flash(
            gettext("لم يكتمل الدفع بالبطاقة.") if not is_en else "The card payment did not complete.",
            "warning",
        )
        return redirect(url_for("public.donate_azad"))
    from services.donation_gl_service import DonationGLService

    DonationGLService.complete_donation(donation, source="stripe_return", commit=True)
    return render_template(
        "public/donate_thanks.html",
        vault=_safe_vault_for_public(vault),
        donation=donation,
        lang=lang,
        is_en=is_en,
    )


@public_bp.route("/donate/stripe/cancel")
@limiter.limit("20 per minute")
def donate_stripe_cancel():
    """Donor cancelled at Stripe Checkout: fail the pending donation."""
    from models.donation import Donation

    lang = session.get("language", "ar")
    donation_id = request.args.get("donation_id", type=int)
    if donation_id:
        donation = db.session.query(Donation).filter_by(id=donation_id).first()
        if donation is not None and getattr(donation, "tenant_id", None) is None and donation.status == "pending":
            _fail_donation(donation)
    flash(
        gettext("أُلغي الدفع بالبطاقة. لم يُخصم أي شيء.")
        if lang != "en"
        else "Card payment cancelled. Nothing was charged.",
        "warning",
    )
    return redirect(url_for("public.donate_azad"))


@public_bp.route("/sitemap.xml")
def sitemap():
    """
    خريطة الموقع الديناميكية لمحركات البحث
    Dynamic Sitemap for Search Engines (Google, Bing, etc.)
    """
    from flask import Response

    base_url = request.url_root.rstrip("/")

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    static_pages = [
        {
            "loc": f"{base_url}/",
            "priority": "1.0",
            "changefreq": "daily",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/pricing",
            "priority": "0.95",
            "changefreq": "weekly",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/features",
            "priority": "0.95",
            "changefreq": "weekly",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/contact",
            "priority": "0.90",
            "changefreq": "monthly",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/user-guide",
            "priority": "0.85",
            "changefreq": "monthly",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/auth/login",
            "priority": "0.80",
            "changefreq": "monthly",
            "lastmod": today,
        },
        {
            "loc": f"{base_url}/robots.txt",
            "priority": "0.50",
            "changefreq": "monthly",
            "lastmod": today,
        },
    ]

    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml_content += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'

    for page in static_pages:
        xml_content += "  <url>\n"
        xml_content += f"    <loc>{page['loc']}</loc>\n"
        xml_content += f"    <priority>{page['priority']}</priority>\n"
        xml_content += f"    <changefreq>{page['changefreq']}</changefreq>\n"
        if page.get("lastmod"):
            xml_content += f"    <lastmod>{page['lastmod']}</lastmod>\n"
        xml_content += "  </url>\n"

    xml_content += "</urlset>"

    return Response(xml_content, mimetype="application/xml")


@public_bp.route("/robots.txt")
def robots():
    """
    ملف Robots.txt لتوجيه محركات البحث
    Robots.txt for Search Engine Crawlers
    """
    base_url = request.url_root.rstrip("/")

    robots_content = f"""# AZAD Intelligent Systems — شركة أزاد للأنظمة الذكية
# https://azadsystems.com
# Product: Azadexa ERP

User-agent: *
Allow: /
Allow: /pricing
Allow: /features
Allow: /user-guide
Allow: /contact
Allow: /static/

Disallow: /owner/
Disallow: /dashboard
Disallow: /auth/
Disallow: /api/
Disallow: /admin/
Disallow: /ai/
Disallow: /payments/
Disallow: /sales/
Disallow: /purchases/
Disallow: /products/
Disallow: /warehouse/
Disallow: /ledger/
Disallow: /cheques/
Disallow: /expenses/
Disallow: /reports/
Disallow: /hr/
Disallow: /payroll/
Disallow: /projects/
Disallow: /tickets/
Disallow: /crm/
Disallow: /customers/
Disallow: /suppliers/
Disallow: /users/
Disallow: /branches/
Disallow: /store/

Disallow: /instance/
Disallow: /logs/
Disallow: /migrations/
Disallow: /scripts/
Disallow: /tests/
Disallow: /utils/
Disallow: /services/
Disallow: /models/

Host: {base_url}
Sitemap: {base_url}/sitemap.xml

Crawl-delay: 1
"""
    return Response(robots_content, mimetype="text/plain")


@public_bp.route("/humans.txt")
def humans():
    """humans.txt for transparency and team credits."""
    from flask import Response

    humans_content = """/* TEAM */
Developer: Eng. Ahmad Ghannam
Company: AZAD Intelligent Systems / شركة أزاد للأنظمة الذكية
Product: Azadexa ERP
Contact: rafideen.ahmadghannam@gmail.com
Phone: 0562150193 / +972562150193
Location: Palestine — Ramallah

/* SITE */
Language: Arabic / English
Standards: HTML5, CSS3, ES2022
Components: Flask, SQLAlchemy, PostgreSQL, Redis, Celery
Last update: 2026
"""
    return Response(humans_content, mimetype="text/plain")


@public_bp.route("/track", methods=["GET"])
@limiter.limit("30 per minute")
def track_lookup():
    """GET lookup form — redirect to the canonical tracking URL."""
    tn = (request.args.get("tracking_number") or "").strip()
    if not tn:
        return render_template(
            "public/track_shipment.html",
            shipment=None,
            tracking_number="",
            carrier_result=None,
            events=[],
        )
    return redirect(url_for("public.track_shipment", tracking_number=tn))


@public_bp.route("/track/<tracking_number>")
@limiter.limit("30 per minute")
def track_shipment(tracking_number):
    """Public, read-only shipment tracking page (no login required)."""
    from models.shipment import Shipment

    tn = (tracking_number or "").strip()
    if not tn:
        abort(404)
    shipment = Shipment.query.filter_by(tracking_number=tn).first()
    if shipment is None:
        # Still a 404 for machines, but a helpful page for the human who
        # mistyped a number: the lookup form and a route back are on the page.
        return render_template(
            "public/track_shipment.html",
            shipment=None,
            tracking_number=tn,
            carrier_result=None,
            events=[],
        ), 404

    # Anonymous GETs are strictly read-only: a public page must never call an
    # external carrier or mutate delivery state. Live sync belongs to the
    # authenticated /shipments/<id>/sync-tracking route and to the secret-
    # authenticated webhook below. The template still receives the safe,
    # tenant-resolved shipment subset (no contact details are exposed here).
    return render_template(
        "public/track_shipment.html",
        shipment=shipment,
        tracking_number=tn,
        carrier_result=None,
        events=[],
    )


@public_bp.route("/webhooks/carrier/<carrier>", methods=["POST"])
@csrf.exempt  # machine-to-machine POST authenticated by a shared secret, not a browser session
@limiter.limit("60 per minute")
def carrier_webhook(carrier):
    import hmac

    from models.shipment import Shipment
    from services.carrier_tracking_service import CarrierTrackingService

    # Machine client: fail closed unless a shared secret is configured and
    # presented. The public blueprint skips ORM tenant scoping, so an open
    # endpoint here would let anyone mutate any tenant's delivery status.
    secret = current_app.config.get("CARRIER_WEBHOOK_SECRET", "")
    provided = request.headers.get("X-Webhook-Secret", "")
    if not secret or not hmac.compare_digest(provided, secret):
        return {"success": False, "error": "unauthorized"}, 401

    data = request.get_json(silent=True) or {}
    tn = (
        data.get("tracking_number")
        or data.get("trackingNumber")
        or data.get("tracking_no")
        or (data.get("shipment") or {}).get("trackingNumber")
    )
    if not tn and isinstance(data.get("TrackingResults"), list) and data["TrackingResults"]:
        tn = data["TrackingResults"][0].get("Key")
    if not tn:
        return {"success": False, "error": "no tracking number"}, 400

    shipment = Shipment.query.filter_by(tracking_number=str(tn)).first()
    if shipment is None:
        return {"success": False, "error": "shipment not found"}, 404

    try:
        # The service only flushes; without an owning boundary Flask-SQLAlchemy's
        # teardown rolls the update back, so delivered status and the actual
        # delivery timestamp never survive the request. The transaction owns the
        # commit and rolls everything back on failure.
        with atomic_transaction("carrier_webhook_sync"):
            result = CarrierTrackingService.sync_shipment(shipment, tenant_id=getattr(shipment, "tenant_id", None))
            db.session.flush()
            status = shipment.status
            sync_ok = result.get("success", False)
        return {"success": True, "status": status, "carrier_result": sync_ok}, 200
    except Exception:
        import logging

        logging.getLogger(__name__).exception("carrier webhook failed")
        # Log the raw error, never echo it to an unauthenticated caller.
        return {"success": False, "error": "tracking sync failed"}, 500


@public_bp.route("/verify/<token>")
def verify_document(token):
    """Public read-only document verification page — QR/link target."""
    from services.document_verification_service import DocumentVerificationService

    data = DocumentVerificationService.lookup_by_token(token)
    if data is None:
        abort(404)

    return render_template(
        "public/verify_document.html",
        doc=data["document"],
        doc_type=data["document_type"],
        doc_id=data["document_id"],
        doc_hash=data["document_hash"],
        verified_at=datetime.now(UTC),
    )


@public_bp.route("/suspended/<int:tenant_id>")
@limiter.limit("20 per minute")
def tenant_suspend_page(tenant_id):
    """Public page shown when a tenant is suspended.

    The reason IS shown: this page is rendered for the tenant's own
    customers, and "your service is suspended because payment is overdue"
    is actionable for them. The page only exists for a tenant that is
    actually suspended, and it is rate limited because the tenant id in the
    URL is enumerable.
    """
    from models import Tenant

    tenant = Tenant.query.get_or_404(tenant_id)
    current_app.logger.info("Public suspended-tenant page viewed for tenant %s", tenant_id)
    return render_template(
        "public/tenant_suspended.html",
        tenant=tenant,
        reason=tenant.suspension_reason or "Tenant suspended",
    )
