"""The live refund page. Start with: gunicorn "live_page.app:create_app()" --workers 1"""

import hashlib
import hmac
import os
from pathlib import Path

from flask import Flask, Response, abort, flash, redirect, render_template, request, url_for

from refund_agent.graph import open_graph
from refund_agent.llm import CATEGORIES

from . import agent, tickets

DEFAULT_FILE = "Live-check refund tickets, 27-30 November 2026.csv"


def create_app() -> Flask:
    agent.check_version()
    password = os.environ.get("APP_PASSWORD", "")
    if len(password) < 12:
        raise RuntimeError("Set APP_PASSWORD to at least 12 characters")

    app = Flask(__name__)
    app.secret_key = hashlib.sha256(b"session:" + password.encode()).digest()
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
    form_token = hmac.new(password.encode(), b"form", hashlib.sha256).hexdigest()
    app.jinja_env.filters["money"] = lambda amount: f"${amount / 100:,.2f}"

    problem, runner = None, None
    try:
        runner = agent.Runner(tickets.load(Path(os.environ.get("TICKETS_FILE", DEFAULT_FILE))))
    except tickets.WrongFile as error:
        problem = str(error)

    def signed_in() -> bool:
        given = request.authorization.password if request.authorization else None
        return hmac.compare_digest((given or "").encode(), password.encode())

    @app.before_request
    def protect():
        # Anyone may look at the page. Everything else needs the password.
        if request.endpoint in ("health", "page") and request.method in ("GET", "HEAD"):
            return None
        if not signed_in():
            return Response("Password needed", 401, {"WWW-Authenticate": 'Basic realm="Refunds"'})
        # Stops another website from submitting these forms with your saved password.
        if request.method == "POST" and not hmac.compare_digest(
            request.form.get("token", "").encode(), form_token.encode()
        ):
            abort(403)
        return None

    @app.after_request
    def headers(response):
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Robots-Tag"] = "noindex"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.get("/healthz")
    def health():
        return "ok"

    @app.get("/sign-in")
    def sign_in():
        return redirect(url_for("page"), 303)

    @app.get("/")
    def page():
        views, rows, owner = [], [], signed_in()
        if runner:
            with open_graph() as graph:
                views = [runner.view(graph, ticket) for ticket in runner.tickets.values()]
            rows = agent.ledger()
        return render_template(
            "page.html",
            version=agent.AGENT_VERSION,
            process=os.getpid(),
            problem=problem,
            views=views,
            ledger=rows,
            busy=bool(runner) and (runner.starting or any(v["status"] == "running" for v in views)),
            temporary=agent.storage_is_temporary(),
            categories=CATEGORIES,
            owner=owner,
            token=form_token if owner else "",
        )

    def done(changed: bool):
        if not changed:
            flash("Nothing was done: that ticket had already moved on. This is its latest state.")
        return redirect(url_for("page"), 303)

    def known(ticket_id: str) -> str:
        if runner is None or ticket_id not in runner.tickets or runner.tickets[ticket_id].declined:
            abort(404)
        return ticket_id

    @app.post("/start")
    def start():
        if runner is None:
            abort(404)
        runner.start_all()
        return done(True)

    @app.post("/tickets/<ticket_id>/<action>")
    def act(ticket_id: str, action: str):
        ticket_id = known(ticket_id)
        if action == "resume":
            return done(runner.resume(ticket_id))
        if action == "approve-and-crash":
            return done(runner.approve_and_crash(ticket_id, request.form.get("checkpoint", "")))
        answers = {
            "approve": ("approval_gate", True),
            "reject": ("approval_gate", False),
            "paid": ("flag_for_human", "paid"),
            "not-paid": ("flag_for_human", "not_paid"),
            "category": ("review_category", request.form.get("category")),
        }
        if action not in answers or (action == "category" and answers[action][1] not in CATEGORIES):
            abort(400)
        step, value = answers[action]
        return done(runner.answer(ticket_id, step, request.form.get("checkpoint", ""), value))

    return app
