"""The command surface — one small function per Picnic API endpoint.

Each command is a thin wrapper that builds a path/body and calls
`session.request(...)`. They read like the methods in
`../picnic-api/src/domains/<domain>/service.ts`; that TS wrapper is the
reference when a route breaks. Grep this file for the command name, compare
with the TS service, fix the path/body/flag, done.

Nothing here models responses — whatever the API returns is returned as-is.
The one deliberate exception to "mirror the TS" is `search`: the old wrapper
extracted `$..sellingUnit` and dropped promo/context data. We return the raw
search page instead (principle: take what we get, non-lossy).
"""

import base64
import datetime
import hashlib
import json
import os
import sys
from urllib.parse import quote

from . import config
from .http import PicnicError

# Options that never take a value (everything else `--name value` consumes one).
FLAG_OPTS = {"general", "picnic", "no-auth", "password-stdin"}

COMMANDS = {}  # name -> function (insertion-ordered; `function.group` holds its help group)


def command(name, group):
    """Register a command function under `name`, tagging it with its help `group`."""
    def register(function):
        function.group = group
        COMMANDS[name] = function
        return function
    return register


# ── Tiny argv accessor ──────────────────────────────────────────────────────
_MISSING = object()


class Args:
    """Parses a command's argv tail into positionals, options and flags.

    Grammar (intentionally simple, so a broken command is easy to read):
      --name value   -> option        --name=value -> option
      --flag         -> flag (only for names in FLAG_OPTS, or when last)
      anything else  -> positional
    """

    def __init__(self, argv):
        self.positionals = []
        self.options = {}
        self.flags = set()
        index = 0
        while index < len(argv):
            token = argv[index]
            if token.startswith("--"):
                name = token[2:]
                if "=" in name:
                    key, value = name.split("=", 1)
                    self.options[key] = value
                elif name in FLAG_OPTS:
                    self.flags.add(name)
                elif index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                    self.options[name] = argv[index + 1]
                    index += 1
                else:
                    self.flags.add(name)
            else:
                self.positionals.append(token)
            index += 1

    def pos(self, index, name, default=_MISSING):
        """Positional by index; raise a usage error when required and missing."""
        if index < len(self.positionals):
            return self.positionals[index]
        if default is not _MISSING:
            return default
        raise PicnicError("usage", f"missing argument: <{name}>", exit_code=2)

    def opt(self, name, default=None):
        return self.options.get(name, default)

    def flag(self, name):
        return name in self.flags

    def rest(self, index):
        """All positionals from `index` onward."""
        return self.positionals[index:]


def _read_body(args):
    """Resolve a request body from --body <json>, --body-file <path|-> or None."""
    body_file = args.opt("body-file")
    if body_file is not None:
        text = sys.stdin.read() if body_file == "-" else _read_file(body_file)
        return json.loads(text)
    body = args.opt("body")
    if body is not None:
        return json.loads(body)
    return None


def _read_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


# ════════════════════════════════════════════════════════════════════════════
# Auth  (../picnic-api/src/domains/auth/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("login", "Auth")
def cmd_login(session, args):
    """login <email> [password] — authenticate and store the auth key.

    Password may be given as the 2nd arg, via $PICNIC_PASSWORD, or on stdin
    with --password-stdin. If 2FA is required the response says so; then run
    `generate-2fa` and `verify-2fa`.
    """
    email = args.pos(0, "email")
    password = args.pos(1, "password", default=None)
    if password is None:
        password = os.environ.get("PICNIC_PASSWORD")
    if password is None and args.flag("password-stdin"):
        password = sys.stdin.readline().rstrip("\n")
    if not password:
        raise PicnicError(
            "usage",
            "missing password (2nd arg, $PICNIC_PASSWORD, or --password-stdin)",
            exit_code=2,
        )

    secret = hashlib.md5(password.encode("utf-8")).hexdigest()
    response = session.send(
        "POST", "/user/login",
        body={"key": email, "secret": secret, "client_id": config.CLIENT_ID},
    )
    data = response.json() or {}
    auth_key = response.headers.get("x-picnic-auth")
    if auth_key:
        session.settings.auth_key = auth_key
        config.update_session(
            auth_key=auth_key,
            country=session.settings.country,
            user_id=data.get("user_id"),
        )
    elif not data.get("second_factor_authentication_required"):
        raise PicnicError("login_failed", "no auth key returned by Picnic",
                          status=response.status, response=data, exit_code=3)
    return data


@command("logout", "Auth")
def cmd_logout(session, args):
    """logout — invalidate the auth key server-side and clear the local session."""
    # Always drop the local key, even if the server rejects an already-dead one —
    # otherwise a stale key lingers in session.json and every later call fails.
    session.persist_rotations = False  # signing out must not re-capture a token
    try:
        session.request("POST", "/user/logout")
    except PicnicError:
        pass
    config.clear_auth()
    return {"status": "logged_out"}


@command("generate-2fa", "Auth")
def cmd_generate_2fa(session, args):
    """generate-2fa [channel] — send a 2FA code (default channel SMS)."""
    channel = args.pos(0, "channel", default="SMS")
    return session.request("POST", "/user/2fa/generate", body={"channel": channel},
                           picnic=True)


@command("verify-2fa", "Auth")
def cmd_verify_2fa(session, args):
    """verify-2fa <code> — complete 2FA login and store the upgraded auth key."""
    code = args.pos(0, "code")
    response = session.send("POST", "/user/2fa/verify", body={"otp": code}, picnic=True)
    auth_key = response.headers.get("x-picnic-auth")
    if not auth_key:
        raise PicnicError("login_failed", "2FA verification returned no auth key",
                          status=response.status, response=response.json(), exit_code=3)
    session.settings.auth_key = auth_key
    config.update_session(auth_key=auth_key)
    return {"status": "ok", "authenticated": True}


@command("auth-import", "Auth")
def cmd_auth_import(session, args):
    """auth-import [token] — seed the session file with an existing auth key.

    Bootstraps a machine without a full login (which needs SMS 2FA) — e.g. a
    token captured from the iOS app. Pass it as an arg, or (safer, keeps it out
    of shell history) on stdin:  `pbpaste | ./picnic auth-import`. From then on
    the CLI keeps it alive by rotation; no env var needed.
    """
    token = args.pos(0, "token", default=None)
    if token is None:
        token = sys.stdin.readline().strip()
    if not token:
        raise PicnicError("usage", "no token given (pass as an arg or on stdin)",
                          exit_code=2)
    config.update_session(auth_key=token)
    return {"status": "ok", "auth_source": "session",
            "auth_days_left": _int_or_none(config.auth_days_left(token))}


def _int_or_none(value):
    return int(value) if value is not None else None


@command("phone-generate", "Auth")
def cmd_phone_generate(session, args):
    """phone-generate <phone> — send a phone-number verification code."""
    phone = args.pos(0, "phone")
    return session.request("POST", "/user/phone_verification/generate",
                           body={"phone_number": phone})


@command("phone-verify", "Auth")
def cmd_phone_verify(session, args):
    """phone-verify <phone> <code> — verify a phone number with its code."""
    phone = args.pos(0, "phone")
    code = args.pos(1, "code")
    return session.request("POST", "/user/phone_verification/verify",
                           body={"otp": code, "phone_number": phone})


# ════════════════════════════════════════════════════════════════════════════
# App  (../picnic-api/src/domains/app/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("bootstrap", "App")
def cmd_bootstrap(session, args):
    """bootstrap — tab-bar config, third-party SDK configs and feature flags."""
    return session.request("GET", "/bootstrap")


@command("page", "App")
def cmd_page(session, args):
    """page <page_id> — fetch any Fusion/PML page by id (e.g. home_page_root)."""
    page_id = args.pos(0, "page_id")
    return session.request("GET", f"/pages/{page_id}", picnic=True)


@command("deeplink", "App")
def cmd_deeplink(session, args):
    """deeplink <url> — resolve a Picnic deeplink URL to its target resource."""
    url = args.pos(0, "url")
    return session.request("POST", "/deeplink/resolve", body={"url": url}, picnic=True)


# ════════════════════════════════════════════════════════════════════════════
# User  (../picnic-api/src/domains/user/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("user", "User")
def cmd_user(session, args):
    """user — details of the logged-in user."""
    return session.request("GET", "/user")


@command("user-info", "User")
def cmd_user_info(session, args):
    """user-info — user info such as toggled features."""
    return session.request("GET", "/user-info")


@command("profile", "User")
def cmd_profile(session, args):
    """profile — profile-menu data, including MGM referral details."""
    return session.request("GET", "/profile-menu?fetch_mgm=true", picnic=True)


@command("feedback", "User")
def cmd_feedback(session, args):
    """feedback <text> — submit a suggestion / feedback."""
    text = args.pos(0, "text")
    return session.request("POST", "/user/suggestion", body={"suggestion": text})


# ════════════════════════════════════════════════════════════════════════════
# Catalog  (../picnic-api/src/domains/catalog/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("search", "Catalog")
def cmd_search(session, args):
    """search <query> — product search. Returns the RAW search page (incl.
    promos and context the old wrapper dropped); jq for the bits you need."""
    query = args.pos(0, "query")
    return session.request(
        "GET", f"/pages/search-page-results?search_term={quote(query, safe='')}", picnic=True)


@command("suggest", "Catalog")
def cmd_suggest(session, args):
    """suggest <query> — search suggestions for a query."""
    query = args.pos(0, "query")
    return session.request("GET", f"/suggest?search_term={quote(query, safe='')}")


@command("product", "Catalog")
def cmd_product(session, args):
    """product <product_id> — full product-details page (Fusion/PML)."""
    product_id = args.pos(0, "product_id")
    path = (
        f"/pages/product-details-page-root?id={quote(product_id, safe='')}"
        "&show_category_action=true&show_remove_from_purchases_page_action=true"
    )
    return session.request("GET", path, picnic=True)


@command("article", "Catalog")
def cmd_article(session, args):
    """article <product_id> — legacy structured article endpoint (/articles/{id})."""
    product_id = args.pos(0, "product_id")
    return session.request("GET", f"/articles/{quote(product_id, safe='')}")


@command("image", "Catalog")
def cmd_image(session, args):
    """image <image_id> [size] [--out FILE] — fetch a product image PNG.

    Sizes: tiny|small|medium|large|extra-large (default medium). Writes to
    --out, otherwise prints a data: URI (a JSON string).
    """
    image_id = args.pos(0, "image_id")
    size = args.pos(1, "size", default="medium")
    static_base = session.settings.url.split("/api/")[0]
    response = session.send("GET", f"{static_base}/static/images/{image_id}/{size}.png")
    out = args.opt("out")
    if out:
        with open(out, "wb") as handle:
            handle.write(response.body)
        return {"path": out, "bytes": len(response.body),
                "content_type": response.headers.get("Content-Type")}
    return "data:image/png;base64," + base64.b64encode(response.body).decode("ascii")


# ════════════════════════════════════════════════════════════════════════════
# Cart  (../picnic-api/src/domains/cart/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("cart", "Cart")
def cmd_cart(session, args):
    """cart — the current shopping cart."""
    return session.request("GET", "/cart", picnic=True)


@command("cart-add", "Cart")
def cmd_cart_add(session, args):
    """cart-add <product_id> [count] — add a product (default count 1)."""
    product_id = args.pos(0, "product_id")
    count = int(args.pos(1, "count", default="1"))
    return session.request("POST", "/cart/add_product",
                           body={"product_id": product_id, "count": count}, picnic=True)


@command("cart-add-many", "Cart")
def cmd_cart_add_many(session, args):
    """cart-add-many <product_id:qty> [...] — bulk add products in one call."""
    pairs = args.rest(0)
    if not pairs:
        raise PicnicError("usage", "expected one or more <product_id:qty>", exit_code=2)
    body = {}
    for pair in pairs:
        product_id, _, qty = pair.partition(":")
        if not qty:
            raise PicnicError("usage", f"expected <product_id:qty>, got '{pair}'",
                              exit_code=2)
        body[product_id] = int(qty)
    return session.request("POST", "/cart/products/add", body=body, picnic=True)


@command("cart-remove", "Cart")
def cmd_cart_remove(session, args):
    """cart-remove <product_id> [count] — remove a product (default count 1)."""
    product_id = args.pos(0, "product_id")
    count = int(args.pos(1, "count", default="1"))
    return session.request("POST", "/cart/remove_product",
                           body={"product_id": product_id, "count": count}, picnic=True)


@command("cart-clear", "Cart")
def cmd_cart_clear(session, args):
    """cart-clear — remove all items from the cart."""
    return session.request("POST", "/cart/clear", picnic=True)


@command("cart-remove-group", "Cart")
def cmd_cart_remove_group(session, args):
    """cart-remove-group <group_id> — remove a whole product group at once."""
    group_id = args.pos(0, "group_id")
    return session.request("POST", "/cart/remove_group", body={"group_id": group_id},
                           picnic=True)


@command("slots", "Cart")
def cmd_slots(session, args):
    """slots — available delivery slots."""
    return session.request("GET", "/cart/delivery_slots")


@command("set-slot", "Cart")
def cmd_set_slot(session, args):
    """set-slot <slot_id> — select a delivery slot."""
    slot_id = args.pos(0, "slot_id")
    return session.request("POST", "/cart/set_delivery_slot", body={"slot_id": slot_id},
                           picnic=True)


@command("min-order", "Cart")
def cmd_min_order(session, args):
    """min-order — minimum order value for the selected slot (needs a slot; else 500)."""
    return session.request("GET", "/user-slot-minimum-order-value/minimum", picnic=True)


@command("order-status", "Cart")
def cmd_order_status(session, args):
    """order-status <order_id> — status of a checkout order."""
    order_id = args.pos(0, "order_id")
    return session.request("GET", f"/cart/checkout/order/{order_id}/status")


@command("confirm-order", "Cart")
def cmd_confirm_order(session, args):
    """confirm-order <order_id> — confirm/place a checkout order."""
    order_id = args.pos(0, "order_id")
    return session.request("POST", f"/cart/checkout/order/{order_id}/confirm")


@command("reorder", "Cart")
def cmd_reorder(session, args):
    """reorder <order_id> [...] — add one or more past orders back into the cart."""
    order_ids = args.rest(0)
    if not order_ids:
        raise PicnicError("usage", "expected one or more <order_id>", exit_code=2)
    return session.request("POST", "/cart/add_orders", body=order_ids, picnic=True)


# ════════════════════════════════════════════════════════════════════════════
# Delivery  (../picnic-api/src/domains/delivery/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("deliveries", "Delivery")
def cmd_deliveries(session, args):
    """deliveries [status ...] — past/current deliveries, optionally filtered by
    status (e.g. CURRENT COMPLETED CANCELLED)."""
    statuses = args.rest(0)
    return session.request("POST", "/deliveries/summary", body=statuses)


@command("delivery", "Delivery")
def cmd_delivery(session, args):
    """delivery <delivery_id> — details of a specific delivery."""
    delivery_id = args.pos(0, "delivery_id")
    return session.request("GET", f"/deliveries/{delivery_id}")


@command("delivery-position", "Delivery")
def cmd_delivery_position(session, args):
    """delivery-position <delivery_id> — live position of a delivery."""
    delivery_id = args.pos(0, "delivery_id")
    return session.request("GET", f"/deliveries/{delivery_id}/position", picnic=True)


@command("delivery-scenario", "Delivery")
def cmd_delivery_scenario(session, args):
    """delivery-scenario <delivery_id> — driver and route info for a delivery."""
    delivery_id = args.pos(0, "delivery_id")
    return session.request("GET", f"/deliveries/{delivery_id}/scenario", picnic=True)


@command("delivery-cancel", "Delivery")
def cmd_delivery_cancel(session, args):
    """delivery-cancel <delivery_id> — cancel an order by delivery id."""
    delivery_id = args.pos(0, "delivery_id")
    return session.request("POST", f"/order/delivery/{delivery_id}/cancel")


@command("delivery-rate", "Delivery")
def cmd_delivery_rate(session, args):
    """delivery-rate <delivery_id> <rating> — rate a delivery 0-10 (once)."""
    delivery_id = args.pos(0, "delivery_id")
    rating = int(args.pos(1, "rating"))
    return session.request("POST", f"/deliveries/{delivery_id}/rating",
                           body={"rating": rating})


@command("delivery-invoice", "Delivery")
def cmd_delivery_invoice(session, args):
    """delivery-invoice <delivery_id> — (re)send the invoice email for a delivery."""
    delivery_id = args.pos(0, "delivery_id")
    return session.request("POST", f"/deliveries/{delivery_id}/resend_invoice_email")


# ════════════════════════════════════════════════════════════════════════════
# Payment  (../picnic-api/src/domains/payment/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("payment-profile", "Payment")
def cmd_payment_profile(session, args):
    """payment-profile — payment profile information."""
    return session.request("GET", "/payment-profile", picnic=True)


@command("wallet", "Payment")
def cmd_wallet(session, args):
    """wallet [page] — a page of wallet transactions (1-based, default 1)."""
    page = int(args.pos(0, "page", default="1"))
    return session.request("POST", "/wallet/transactions", body={"page_number": page})


@command("wallet-tx", "Payment")
def cmd_wallet_tx(session, args):
    """wallet-tx <transaction_id> — details of one wallet transaction."""
    transaction_id = args.pos(0, "transaction_id")
    return session.request("GET", f"/wallet/transactions/{transaction_id}")


# ════════════════════════════════════════════════════════════════════════════
# Consent  (../picnic-api/src/domains/consent/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("consent-settings", "Consent")
def cmd_consent_settings(session, args):
    """consent-settings [--general] — consent settings page (all, or general only)."""
    prefix = "/general" if args.flag("general") else ""
    return session.request("GET", f"/consents{prefix}/settings-page")


@command("consents-general", "Consent")
def cmd_consents_general(session, args):
    """consents-general — the general consent request."""
    return session.request("GET", "/consents/general")


# ════════════════════════════════════════════════════════════════════════════
# Content  (../picnic-api/src/domains/content/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("faq", "Content")
def cmd_faq(session, args):
    """faq — the FAQ content page (PML)."""
    return session.request("GET", "/content/faq", picnic=True)


@command("search-empty-state", "Content")
def cmd_search_empty_state(session, args):
    """search-empty-state — the search empty-state content (PML)."""
    return session.request("GET", "/content/search_empty_state", picnic=True)


# ════════════════════════════════════════════════════════════════════════════
# Customer service  (../picnic-api/src/domains/customer-service/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("cs-contact", "Customer Service")
def cmd_cs_contact(session, args):
    """cs-contact — customer-service contact details and opening times."""
    return session.request("GET", "/cs-contact-info", picnic=True)


@command("cs-contact-public", "Customer Service")
def cmd_cs_contact_public(session, args):
    """cs-contact-public [country] — CS contact info without auth (public API)."""
    country = args.pos(0, "country", default=session.settings.country)
    public_base = session.settings.url.replace("/api/", "/public-api/")
    return session.send("GET", f"{public_base}/cs-contact-info",
                        extra_headers={"picnic-country": country}).json()


@command("messages", "Customer Service")
def cmd_messages(session, args):
    """messages [--position P[,P]] — in-app popup/message-bar messages."""
    positions = args.opt("position")
    query = ""
    if positions:
        query = "?" + "&".join(f"display_position={quote(p, safe='')}"
                               for p in positions.split(","))
    return session.request("GET", f"/messages{query}", picnic=True)


@command("reminders", "Customer Service")
def cmd_reminders(session, args):
    """reminders — the user's configured delivery reminders."""
    return session.request("GET", "/reminders", picnic=True)


@command("parcels", "Customer Service")
def cmd_parcels(session, args):
    """parcels — externally shipped parcels tracked via a carrier."""
    return session.request("GET", "/parcels", picnic=True)


# ════════════════════════════════════════════════════════════════════════════
# Recipe / meal planner  (../picnic-api/src/domains/recipe/service.ts)
# ════════════════════════════════════════════════════════════════════════════
@command("recipes-page", "Recipe")
def cmd_recipes_page(session, args):
    """recipes-page — the meals / meal-planner overview page."""
    return session.request("GET", "/pages/meals-page-root", picnic=True)


@command("cookbook", "Recipe")
def cmd_cookbook(session, args):
    """cookbook — the user's recipes grouped by segment."""
    return session.request("GET", "/pages/cookbook-page-content", picnic=True)


@command("recipe", "Recipe")
def cmd_recipe(session, args):
    """recipe <recipe_id> — a recipe/selling-group detail page."""
    recipe_id = args.pos(0, "recipe_id")
    return session.request(
        "GET",
        f"/pages/selling-group-details-page?selling_group_id={quote(recipe_id, safe='')}",
        picnic=True,
    )


@command("recipe-save", "Recipe")
def cmd_recipe_save(session, args):
    """recipe-save <recipe_id> — save a recipe to the user's saved recipes."""
    recipe_id = args.pos(0, "recipe_id")
    # Match the app's JS `toISOString()` form: millisecond precision, trailing "Z".
    saved_at = (datetime.datetime.now(datetime.timezone.utc)
                .isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    return session.request("POST", "/pages/task/recipe-saving",
                           body={"payload": {"recipe_id": recipe_id,
                                             "saved_at": saved_at}}, picnic=True)


@command("recipe-unsave", "Recipe")
def cmd_recipe_unsave(session, args):
    """recipe-unsave <recipe_id> — remove a recipe from saved recipes."""
    recipe_id = args.pos(0, "recipe_id")
    return session.request("POST", "/pages/task/recipe-saving",
                           body={"payload": {"recipe_id": recipe_id,
                                             "saved_at": None}}, picnic=True)


@command("meal-assign", "Recipe")
def cmd_meal_assign(session, args):
    """meal-assign <selling_group_id> [--day N] [--portions N] — plan a recipe
    bundle into the basket for a delivery day."""
    selling_group_id = args.pos(0, "selling_group_id")
    payload = {"selling_group_id": selling_group_id}
    if args.opt("day") is not None:
        payload["day_offset"] = int(args.opt("day"))
    if args.opt("portions") is not None:
        payload["portions"] = int(args.opt("portions"))
    return session.request("POST", "/pages/task/assign-selling-group-to-basket",
                           body={"payload": payload}, picnic=True)


@command("meal-portions", "Recipe")
def cmd_meal_portions(session, args):
    """meal-portions <selling_group_id> <day> <portions> — change a planned
    recipe's portion count."""
    selling_group_id = args.pos(0, "selling_group_id")
    day = int(args.pos(1, "day"))
    portions = int(args.pos(2, "portions"))
    return session.request(
        "POST", "/pages/task/update-selling-group-number-of-portions-task",
        body={"payload": {"selling_group_id": selling_group_id,
                          "day_offset": day, "portions": portions}}, picnic=True)


@command("meal-remove", "Recipe")
def cmd_meal_remove(session, args):
    """meal-remove <selling_group_id> — remove a recipe bundle from the basket."""
    selling_group_id = args.pos(0, "selling_group_id")
    return session.request("POST", "/pages/task/remove-selling-group-from-basket",
                           body={"payload": {"selling_group_id": selling_group_id}},
                           picnic=True)


# ════════════════════════════════════════════════════════════════════════════
# Store & referral  (from ../picnic-api/lib/static/routes.js — Picnic Android app)
# ════════════════════════════════════════════════════════════════════════════
@command("my-store", "Store")
def cmd_my_store(session, args):
    """my-store [depth] — the legacy storefront/home data (default depth 0)."""
    depth = int(args.pos(0, "depth", default="0"))
    return session.request("GET", f"/my_store?depth={depth}")


@command("mgm", "Store")
def cmd_mgm(session, args):
    """mgm — member-get-member (referral) info."""
    return session.request("GET", "/mgm")


# ════════════════════════════════════════════════════════════════════════════
# Generic escape hatch + session inspection
# ════════════════════════════════════════════════════════════════════════════
@command("raw", "Generic")
def cmd_raw(session, args):
    """raw <METHOD> <path> [--body JSON | --body-file F|-] [--picnic] [--no-auth]

    Call any endpoint directly — the `sendRequest` escape hatch. Use it for
    routes not yet mapped, or to A/B a fix before editing commands.py. Always
    hits the network (the cache is bypassed) so debugging never sees stale data.
    """
    method = args.pos(0, "method").upper()
    path = args.pos(1, "path")
    body = _read_body(args)
    session.cache = None  # escape hatch is always live
    if args.flag("no-auth"):
        session.settings.auth_key = None
    return session.request(method, path, body=body, picnic=args.flag("picnic"))


@command("whoami", "Session")
def cmd_whoami(session, args):
    """whoami — show the active session (country, auth status, token runway).

    Auth telemetry (source, expiry, days left, last rotation) lets you confirm
    the token is being kept alive by use. The auth key itself is never printed.
    """
    stored = config.load_session()
    auth_key = session.settings.auth_key
    expiry = config.auth_expiry(auth_key)
    days_left = config.auth_days_left(auth_key)
    return {
        "country": session.settings.country,
        "api_version": session.settings.api_version,
        "url": session.settings.url,
        "authenticated": bool(auth_key),
        "auth_source": session.settings.auth_source,
        "auth_expires": expiry.isoformat().replace("+00:00", "Z") if expiry else None,
        "auth_days_left": int(days_left) if days_left is not None else None,
        "auth_rotated_at": stored.get("auth_rotated_at"),
        "user_id": stored.get("user_id"),
        "session_file": config.session_path(),
    }
